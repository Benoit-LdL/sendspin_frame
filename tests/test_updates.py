"""Update checks / updates from Home Assistant (no root, apt or MQTT broker needed)."""

from __future__ import annotations

import asyncio
import json
import sys
import textwrap

from sendspin_frame import update_helper as helper
from sendspin_frame.config import MqttConfig, UpdatesConfig
from sendspin_frame.mqtt import MqttBridge, make_update_entities
from sendspin_frame.updates import Report, UpdateManager

APT_SIM = textwrap.dedent("""\
    Inst libc6 [2.36-9+deb12u3] (2.36-9+deb12u4 Debian:12.5/stable [arm64])
    Conf libc6 (2.36-9+deb12u4 Debian:12.5/stable [arm64])
    Inst raspberrypi-sys-mods [20231127] (20240101 Raspbian:bookworm [all])
    Inst linux-image-6.6.31+rpt-rpi-v8 (1:6.6.31-1+rpt1 Raspbian:bookworm [arm64])
    Remv old-package [1.0]
""")


def test_helper_parses_apt_simulation():
    pkgs = helper.parse_apt_simulation(APT_SIM)
    assert [p["name"] for p in pkgs] == ["libc6", "raspberrypi-sys-mods",
                                         "linux-image-6.6.31+rpt-rpi-v8"]
    assert pkgs[0]["installed"] == "2.36-9+deb12u3" and pkgs[0]["latest"] == "2.36-9+deb12u4"
    assert pkgs[2]["installed"] is None  # a new dependency


def test_helper_skips_pinned_and_itself():
    pins = helper.exact_pins(["sendspin==9.1.0", "pillow>=10.1", 'aiomqtt>=2.3; python_version>"3"',
                              "Some_Thing == 1.0"])
    assert pins == {"sendspin", "some-thing"}
    listing = [
        {"name": "sendspin", "version": "9.1.0", "latest_version": "9.2.0"},
        {"name": "pillow", "version": "10.1.0", "latest_version": "11.0.0"},
        {"name": "sendspin-frame", "version": "0.1.0", "latest_version": "9.9"},
    ]
    out = helper.outdated_python_packages(listing, pins)
    assert out == [{"name": "pillow", "installed": "10.1.0", "latest": "11.0.0"}]


def test_helper_parses_update_conf():
    conf = helper.parse_update_conf('# comment\nORIGIN="https://x/y.git"\nBRANCH=main\n'
                                    'COMMIT=abc\n\nbad line\n')
    assert conf == {"ORIGIN": "https://x/y.git", "BRANCH": "main", "COMMIT": "abc"}


def test_helper_usage_and_root_check():
    assert helper.main(["bogus"]) == 2
    assert helper.main([]) == 2


def test_helper_reboot_waits_for_updates(monkeypatch):
    import subprocess

    calls = []
    busy = {"active": True}

    def fake_run(cmd, check=False, **kw):
        calls.append(cmd)
        active = cmd[:2] == ["systemctl", "is-active"] and busy["active"]
        return subprocess.CompletedProcess(cmd, 0 if active or cmd[1] == "reboot" else 3)

    monkeypatch.setattr(helper.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(helper.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(helper.subprocess, "run", fake_run)
    assert helper.main(["reboot"]) == 1  # an update is running: not now
    assert ["systemctl", "reboot"] not in calls
    busy["active"] = False
    assert helper.main(["reboot"]) == 0
    assert calls[-1] == ["systemctl", "reboot"]


def test_report_counts():
    r = Report.from_dict({
        "system": {"packages": [{"name": "a", "installed": "1", "latest": "2"}],
                   "reboot_required": True},
        "python": {"packages": [{"name": "pillow", "installed": "1", "latest": "2"},
                                {"name": "numpy", "installed": "1", "latest": "2"}]},
        "app": {"installed": "abc", "latest": "def", "behind": 3, "latest_change": "Fix"},
        "errors": [],
    })
    assert (r.system_count, r.app_count, r.reboot_required) == (1, 3, True)
    # A part that failed stays unknown instead of showing 0.
    assert Report.from_dict({}).app_count is None and Report.from_dict({}).system_count is None
    assert Report.from_dict({"python": {"packages": []}, "app": {"behind": None}}).app_count == 0


def _fake_helper(tmp_path, report: dict, fail_action: str | None = None) -> list[str]:
    """A stand-in for `sudo sendspin-frame-update`: logs the actions it gets to a file."""
    script = tmp_path / "helper.py"
    log = tmp_path / "actions.log"
    script.write_text(textwrap.dedent(f"""\
        import json, sys
        action = sys.argv[1]
        open({str(log)!r}, "a").write(action + "\\n")
        if action == {fail_action!r}:
            print("boom", file=sys.stderr); sys.exit(3)
        if action == "check":
            print({json.dumps(report)!r})
        else:
            print("==> apt-get update", flush=True)
            print("Get:1 http://deb\\r\\nUnpacking libc6 (2) over (1) ...", flush=True)
            print("Setting up libc6 (2) ...")
        """))
    return [sys.executable, "-I", str(script)]


def _actions(tmp_path) -> list[str]:
    return (tmp_path / "actions.log").read_text().split()


def test_manager_check_and_update(tmp_path):
    report = {
        "system": {"packages": [{"name": "libc6", "installed": "1", "latest": "2"}],
                   "reboot_required": False},
        "python": {"packages": [{"name": "pillow", "installed": "10", "latest": "11"}]},
        "app": {"installed": "abc1234", "latest": "def5678", "behind": 2, "latest_change": "x"},
        "errors": ["python: uv not found"],
    }
    changes = []
    outputs = []
    m = UpdateManager(UpdatesConfig(), _fake_helper(tmp_path, report),
                      on_change=lambda: changes.append(m.status),
                      on_output=lambda: outputs.append(m.screen_console()))

    async def go():
        assert m.system_count() is None  # unknown before the first check
        assert m.screen_notice() is None
        assert await m.check()
        # Newer code + 1 Python package: shown with and without the system stats.
        assert m.screen_notice() == "Updates: sendspin-frame 2"
        assert m.system_count() == 1 and m.app_count() == 2
        assert m.system_attributes()["packages"] == ["libc6 1 -> 2"]
        attrs = m.app_attributes()
        assert attrs["python_packages"] == ["pillow 10 -> 11"]
        assert (attrs["installed_version"], attrs["commits_behind"]) == ("abc1234", 2)
        assert m.status_text() == "Idle"
        assert m.status_attributes()["check_errors"] == ["python: uv not found"]
        assert m.status_attributes()["last_check"].endswith("+00:00")
        assert changes == ["checking", "idle"]
        assert m.screen_summary() == "Updates: sendspin-frame 2  ·  system 1"
        assert m.screen_console() is None
        assert await m.update("system")
        assert _actions(tmp_path) == ["check", "system", "check"]
        assert changes[2:] == ["updating_system", "idle", "checking", "idle"]
        # The output came line by line, and stays on screen for a while after the end.
        assert outputs[0] == ("running", "Updating system packages…", ())
        assert m.screen_console() == ("done", "System packages updated", (
            "==> apt-get update", "Get:1 http://deb", "Unpacking libc6 (2) over (1) ...", "Setting up libc6 (2) ..."))
        m._console_hide()
        assert m.screen_console() is None

    asyncio.run(go())


def test_sendspin_frame_line_does_not_depend_on_the_stats():
    m = UpdateManager(UpdatesConfig(), ["true"])
    # Only Python packages behind (no new commit): still a sendspin-frame update.
    m.report = Report.from_dict({"system": {"packages": [{"name": "a"}]},
                                 "python": {"packages": [{"name": "pillow"}]},
                                 "app": {"behind": 0}})
    assert m.screen_notice() == "Updates: sendspin-frame 1"
    assert m.screen_summary() == "Updates: sendspin-frame 1  ·  system 1"
    m.report = Report.from_dict({"system": {"packages": [{"name": "a"}]},
                                 "python": {"packages": []}, "app": {"behind": 0}})
    assert m.screen_notice() is None  # system packages only show with the stats
    assert m.screen_summary() == "Updates: system 1"
    m.status = "updating_app"
    assert m.screen_notice() == m.screen_summary() == "Updating sendspin-frame…"
    m.status = "updating_all"
    assert m.screen_notice() == "Updating sendspin-frame…"
    assert m.screen_summary() == "Updating system packages and sendspin-frame…"


def test_helper_all_runs_system_then_app(monkeypatch):
    calls = []
    monkeypatch.setattr(helper.os, "geteuid", lambda: 0)
    monkeypatch.setattr(helper, "update_system", lambda: calls.append("system"))
    monkeypatch.setattr(helper, "update_app", lambda: calls.append("app"))
    assert helper.main(["--detached", "all"]) == 0
    assert calls == ["system", "app"]  # app last: it restarts the service

    def failing() -> None:
        calls.append("system")
        raise helper.subprocess.CalledProcessError(100, ["apt-get"])

    calls.clear()
    monkeypatch.setattr(helper, "update_system", failing)
    assert helper.main(["--detached", "all"]) == 100
    assert calls == ["system"]  # no app update after a failed system update


def test_manager_reports_failures_and_ignores_requests_while_busy(tmp_path):
    m = UpdateManager(UpdatesConfig(), _fake_helper(tmp_path, {}, fail_action="app"))

    async def go():
        assert not await m.update("app")
        assert m.status_text() == "Failed" and "boom" in m.error
        state, title, lines = m.screen_console()
        assert (state, title) == ("failed", "sendspin-frame update failed") and "boom" in lines[-1]
        assert _actions(tmp_path) == ["app"]  # no re-check after a failure
        # Buttons do nothing while an action runs.
        task = asyncio.ensure_future(m.update("system"))
        await asyncio.sleep(0)
        assert m.busy
        m.request_update("app")
        m.request_check()
        assert await task
        await asyncio.sleep(0.2)
        assert _actions(tmp_path) == ["app", "system", "check"]

    asyncio.run(go())


def test_manager_handles_missing_helper():
    m = UpdateManager(UpdatesConfig(), ["/nonexistent/sendspin-frame-update"])
    assert not asyncio.run(m.check())
    assert m.status == "failed" and "cannot run" in m.error


def test_update_entities_discovery(tmp_path):
    m = UpdateManager(UpdatesConfig(), _fake_helper(tmp_path, {}))
    ents = make_update_entities(m)
    b = MqttBridge(MqttConfig(host="x"), "TV", ents)
    by_key = {e.key: e for e in ents}
    p = json.loads(b.discovery_payload(by_key["system_updates"]))
    assert p["state_topic"] == "sendspin_frame/tv/system_updates"
    assert p["json_attributes_topic"] == "sendspin_frame/tv/system_updates/attributes"
    assert p["unit_of_measurement"] == "packages" and "command_topic" not in p
    assert b.discovery_topic(by_key["system_updates"]) == "homeassistant/sensor/tv/system_updates/config"
    p = json.loads(b.discovery_payload(by_key["update_system"]))
    assert p["command_topic"] == "sendspin_frame/tv/update_system/set"
    assert p["payload_press"] == "PRESS" and "state_topic" not in p
    assert json.loads(b.discovery_payload(by_key["update_status"]))["entity_category"] == "diagnostic"
    # Unknown counts aren't published (the retained value stays); the status always is.
    assert by_key["system_updates"].state_payload() is None
    assert by_key["update_status"].state_payload() == "Idle"
    assert not by_key["update_system"].restorable and by_key["update_system"].has_command
    p = json.loads(b.discovery_payload(by_key["update_all"]))
    assert p["command_topic"] == "sendspin_frame/tv/update_all/set" and p["name"] == "Update all"


def test_helper_sendspin_packages():
    listing = [
        {"name": "aiosendspin", "version": "10.2.2", "latest_version": "12.1.0"},
        {"name": "pillow", "version": "10.1.0", "latest_version": "11.0.0"},
    ]
    installed = {"sendspin": "9.1.0", "aiosendspin": "10.2.2", "aiosendspin_mpris": "2.1.1",
                 "sendspin-frame": "0.1.0", "pillow": "10.1.0"}
    assert helper.sendspin_packages(installed, listing) == [
        {"name": "aiosendspin", "installed": "10.2.2", "latest": "12.1.0"},
        {"name": "aiosendspin_mpris", "installed": "2.1.1", "latest": "2.1.1"},
        {"name": "sendspin", "installed": "9.1.0", "latest": "9.1.0"},  # not listed: up to date
    ]
    # Pinned by sendspin, so not something "Update sendspin-frame" could upgrade.
    assert helper.outdated_python_packages(listing, set()) == [
        {"name": "pillow", "installed": "10.1.0", "latest": "11.0.0"}]


def test_helper_reads_the_sendspin_pin():
    pyproject = textwrap.dedent("""\
        dependencies = [
            # Pinned: we extend the upstream daemon class.
            "sendspin==9.1.0",
            "pillow>=10.1",
        ]
    """)
    assert helper.sendspin_requirement(pyproject) == "sendspin==9.1.0"
    assert helper.sendspin_requirement("'sendspin ~= 9.2'") == "sendspin~=9.2"
    assert helper.sendspin_requirement('name = "sendspin-frame"') is None


def test_manager_sendspin_updates():
    m = UpdateManager(UpdatesConfig(), ["true"])
    assert m.sendspin_count() is None
    m.report = Report.from_dict({
        "system": {"packages": [{"name": "a"}]}, "python": {"packages": []}, "app": {"behind": 0},
        "sendspin": {"packages": [
            {"name": "aiosendspin", "installed": "10.2.2", "latest": "12.1.0"},
            {"name": "sendspin", "installed": "9.1.0", "latest": "9.1.0"}],
            "required": "sendspin==9.1.0", "latest_required": "sendspin==9.2.0"},
    })
    assert m.sendspin_count() == 1
    attrs = m.sendspin_attributes()
    assert attrs["packages"] == ["aiosendspin 10.2.2 -> 12.1.0"]
    assert attrs["installed"] == {"aiosendspin": "10.2.2", "sendspin": "9.1.0"}
    assert (attrs["installed_version"], attrs["latest_version"]) == ("9.1.0", "9.1.0")
    assert attrs["pin_update_available"] is True
    # Only with the system stats, like the system packages.
    assert m.screen_notice() is None
    assert m.screen_summary() == "Updates: sendspin 1  ·  system 1"
    # A failed check of that part: unknown, not 0.
    m.report = Report.from_dict({"python": {"packages": []}})
    assert m.sendspin_count() is None and m.sendspin_attributes()["packages"] == []


def test_sendspin_updates_entity():
    m = UpdateManager(UpdatesConfig(), ["true"])
    by_key = {e.key: e for e in make_update_entities(m)}
    e = by_key["sendspin_updates"]
    b = MqttBridge(MqttConfig(host="x"), "TV", list(by_key.values()))
    p = json.loads(b.discovery_payload(e))
    assert p["name"] == "Sendspin updates" and p["unit_of_measurement"] == "packages"
    assert p["state_topic"] == "sendspin_frame/tv/sendspin_updates"
    assert e.state_payload() is None  # unknown before the first check


def test_check_sendspin_spots_missing_hooks(monkeypatch, caplog):
    from sendspin_frame import daemon

    assert daemon.check_sendspin()  # the installed sendspin has everything
    monkeypatch.setattr(daemon, "SENDSPIN_HOOKS", ("_create_client", "_gone_in_a_new_release"))
    with caplog.at_level("ERROR"):
        assert not daemon.check_sendspin()
    assert "_gone_in_a_new_release" in caplog.text and "sendspin==" in caplog.text


UV_DRY_RUN = textwrap.dedent("""\
    Using Python 3.13.5 environment at: /opt/sendspin-frame/.venv
    Resolved 43 packages in 5.94s
    Would download 2 packages
    Would uninstall 2 packages
    Would install 2 packages
     - pillow==11.0.0
     + pillow==11.1.0
     - sendspin-frame==0.1.0 (from file:///opt/sendspin-frame)
     + sendspin-frame @ file:///opt/sendspin-frame
""")


def test_helper_counts_only_what_an_update_would_install():
    """sendspin 9.1.0 asks for aiosendspin~=10.2.2: a newer aiosendspin waits for sendspin."""
    installable = helper.parse_dry_run(UV_DRY_RUN)
    assert installable == {"pillow": "11.1.0"}  # not sendspin-frame itself
    listing = [
        {"name": "aiosendspin", "version": "10.2.2", "latest_version": "12.1.1"},
        {"name": "aiosendspin-mpris", "version": "2.1.1", "latest_version": "3.0.0"},
        {"name": "pillow", "version": "11.0.0", "latest_version": "12.0.0"},
        {"name": "numpy", "version": "2.0.0", "latest_version": "2.1.0"},  # held back
    ]
    # Python packages: the version the update would install, held-back ones left out.
    assert helper.outdated_python_packages(listing, set(), installable) == [
        {"name": "pillow", "installed": "11.0.0", "latest": "11.1.0"}]
    installed = {"sendspin": "9.1.0", "aiosendspin": "10.2.2", "aiosendspin_mpris": "2.1.1"}
    pkgs = helper.sendspin_packages(installed, listing, installable)
    assert pkgs[0] == {"name": "aiosendspin", "installed": "10.2.2", "latest": "12.1.1",
                       "installable": None}
    r = Report.from_dict({"sendspin": {"packages": pkgs}})
    assert r.sendspin_count == 0
    assert [p["name"] for p in r.sendspin_waiting] == ["aiosendspin", "aiosendspin_mpris"]
    m = UpdateManager(UpdatesConfig(), ["true"])
    m.report = r
    attrs = m.sendspin_attributes()
    assert attrs["packages"] == [] and attrs["waiting_for_sendspin"] == [
        "aiosendspin 10.2.2 -> 12.1.1", "aiosendspin_mpris 2.1.1 -> 3.0.0"]
    # A newer sendspin that allows a newer library: counted, at the version it would get.
    pkgs[0]["installable"] = "11.0.0"
    r = Report.from_dict({"sendspin": {"packages": pkgs}})
    assert r.sendspin_count == 1 and r.sendspin_outdated[0]["latest"] == "11.0.0"
    assert [p["name"] for p in r.sendspin_waiting] == ["aiosendspin", "aiosendspin_mpris"]


def test_helper_check_survives_a_failed_dry_run(monkeypatch):
    def fail():
        raise helper.subprocess.CalledProcessError(2, ["uv"], stderr="network down")

    monkeypatch.setattr(helper, "read_update_conf", lambda: {})
    monkeypatch.setattr(helper, "check_system", lambda: {"packages": []})
    monkeypatch.setattr(helper, "outdated_listing", lambda: [
        {"name": "pillow", "version": "1", "latest_version": "2"}])
    monkeypatch.setattr(helper, "installable_upgrades", fail)
    report = helper.check()
    assert report["python"]["packages"] == [{"name": "pillow", "installed": "1", "latest": "2"}]
    assert any(e.startswith("upgrades:") and "network down" in e for e in report["errors"])


def test_manager_restart_during_update_is_not_a_failure(monkeypatch):
    """The restart at the end of an update stops us (SIGTERM) while we follow it."""
    import signal

    m = UpdateManager(UpdatesConfig(), ["true"])

    async def stopped(action, timeout, on_line=None):
        return -signal.SIGTERM, "", ""

    monkeypatch.setattr(m, "_helper", stopped)
    assert not asyncio.run(m.update("app"))
    assert m.status_text() == "Idle" and m.error is None
