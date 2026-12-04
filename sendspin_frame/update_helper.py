"""Root helper: checks for and installs updates, reboots. Run as `sendspin-frame-update <action>`.

The service runs as the unprivileged `sendspin` user, so install.sh puts a tiny wrapper at
/usr/local/sbin/sendspin-frame-update (which runs this module with the venv's Python) and a
sudoers rule that lets the service user run exactly that command as root, see
/etc/sudoers.d/sendspin-frame.

Actions:
    check     apt-get update, then print a JSON report (stdout) of what can be updated:
              Raspberry Pi OS packages, Python packages in the venv, sendspin-frame itself
              (new commits on the branch it was installed from), and the Sendspin packages
              (sendspin, aiosendspin, ...: newer releases on PyPI, reported on their own,
              see `check_sendspin`).
    system    apt-get full-upgrade + autoremove.
    app       Fetch the newest sendspin-frame into /usr/local/src/sendspin-frame and run its
              install.sh (which upgrades the Python packages and restarts the service). Without
              a known git origin, it only upgrades the Python packages and restarts.
    all       `system`, then `app` (in that order: `app` ends with the restart), in one go.
    reboot    Restart the Pi (the "Restart" button in Home Assistant).

`system`, `app` and `all` run detached, as a transient systemd unit (sendspin-frame-update.service),
so they survive the restart of sendspin-frame that an update brings, and so stopping
sendspin-frame can never interrupt dpkg half-way. The unit name doubles as a lock: a second
update can't start while one runs. While it runs, the unit's output (from the journal) is
copied to our stdout, line by line, for the live view on the screen. `check` runs in the
foreground and prints the report.

/etc/sendspin-frame/update.conf (written by install.sh) tells where the code came from:
    ORIGIN=https://github.com/.../sendspin_frame.git
    BRANCH=main
    COMMIT=<installed commit>
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from importlib.metadata import PackageNotFoundError, distributions, requires
from pathlib import Path
from typing import Any

APP_DIR = Path("/opt/sendspin-frame")
VENV_PYTHON = APP_DIR / ".venv/bin/python"
UPDATE_CONF = Path("/etc/sendspin-frame/update.conf")
SRC_DIR = Path("/usr/local/src/sendspin-frame")
UNIT = "sendspin-frame-update"
SERVICE = "sendspin-frame.service"
REBOOT_REQUIRED = Path("/var/run/reboot-required")
DIST_NAME = "sendspin-frame"
# Don't fail on another apt process: wait up to this long for its lock.
APT_LOCK_WAIT_S = 600

# The Sendspin packages: the audio player everything relies on, and its protocol libraries.
# Reported on their own ("Sendspin updates") and left out of the Python package count. sendspin
# itself moves with every "Update sendspin-frame"; its libraries follow what the installed
# sendspin asks for (aiosendspin~=10.2.2 for 9.1.0), so they may show newer releases that
# only a newer sendspin will bring.
SENDSPIN_PREFIXES = ("sendspin", "aiosendspin")
# The sendspin requirement in a pyproject.toml: "sendspin==9.1.0" (any operator).
_SENDSPIN_REQ_RE = re.compile(r"""["'](sendspin\s*(?:===|[=<>~!]=?)[^"';,]*)""")

# `uv pip install --dry-run` lines for what it would install: " + aiosendspin==12.1.1".
_DRY_RUN_RE = re.compile(r"^\s*\+\s+([A-Za-z0-9._-]+)==(\S+)\s*$")

# `apt-get -s full-upgrade` lines: "Inst libc6 [2.36-9] (2.36-9+deb12u4 Debian:12.4 [arm64])".
# New dependencies have no "[old]" part.
_INST_RE = re.compile(r"^Inst (\S+)(?: \[([^\]]*)\])? \((\S+)")


def log(msg: str) -> None:
    print(msg, flush=True)


def run(cmd: list[str], *, check: bool = True, capture: bool = False,
        env: dict[str, str] | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess:
    full_env = dict(os.environ)
    full_env.setdefault("HOME", "/root")  # uv keeps its cache under $HOME
    full_env["DEBIAN_FRONTEND"] = "noninteractive"
    if env:
        full_env.update(env)
    return subprocess.run(cmd, check=check, env=full_env, cwd=cwd, text=True,
                          stdout=subprocess.PIPE if capture else None,
                          stderr=subprocess.PIPE if capture else None)


# --------------------------------------------------------------------------- pure helpers


def parse_apt_simulation(text: str) -> list[dict[str, str | None]]:
    """Packages that `apt-get -s full-upgrade` would install or upgrade."""
    found = []
    for line in text.splitlines():
        m = _INST_RE.match(line)
        if m:
            found.append({"name": m.group(1), "installed": m.group(2), "latest": m.group(3)})
    return found


def exact_pins(requirements: list[str] | None) -> set[str]:
    """Names of dependencies pinned with `==` (we can't upgrade those, so don't count them)."""
    pins = set()
    for req in requirements or []:
        m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*==", req.split(";")[0])
        if m:
            pins.add(m.group(1).lower().replace("_", "-"))
    return pins


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def is_sendspin_package(name: str) -> bool:
    n = normalize(name)
    return n != DIST_NAME and n.startswith(SENDSPIN_PREFIXES)


def parse_dry_run(text: str) -> dict[str, str]:
    """What `uv pip install --dry-run` would install: normalized name -> version (not
    sendspin-frame itself, which it always rebuilds)."""
    found = {}
    for line in text.splitlines():
        m = _DRY_RUN_RE.match(line)
        if m and normalize(m.group(1)) != DIST_NAME:
            found[normalize(m.group(1))] = m.group(2)
    return found


def outdated_python_packages(listing: list[dict[str, Any]], pinned: set[str],
                             installable: dict[str, str] | None = None) -> list[dict]:
    """Keep what `uv pip install --upgrade` would actually change (not pins, not ourselves, not
    the Sendspin packages: see `sendspin_packages`). `installable` (see `installable_upgrades`):
    only those, at the version they'd get; None = every newer release (no dry run)."""
    skip = pinned | {DIST_NAME}
    out = []
    for p in listing:
        name = normalize(p.get("name", ""))
        if name in skip or is_sendspin_package(name):
            continue
        latest = p.get("latest_version")
        if installable is not None:
            if name not in installable:
                continue  # held back by another package's requirement
            latest = installable[name]
        out.append({"name": p["name"], "installed": p.get("version"), "latest": latest})
    return out


def sendspin_packages(installed: dict[str, str], listing: list[dict[str, Any]],
                      installable: dict[str, str] | None = None) -> list[dict[str, str | None]]:
    """Every installed Sendspin package with its newest release (`installed`: name -> version;
    `listing`: `uv pip list --outdated`, so a package missing there is up to date). With
    `installable` (see `installable_upgrades`), also the version an update would install
    ("installable", None = none: a newer release waits for a sendspin that allows it)."""
    newest = {normalize(p.get("name", "")): p.get("latest_version") for p in listing}
    out: list[dict[str, str | None]] = []
    for name, ver in sorted(installed.items(), key=lambda kv: normalize(kv[0])):
        if not is_sendspin_package(name):
            continue
        entry: dict[str, str | None] = {"name": name, "installed": ver,
                                        "latest": newest.get(normalize(name)) or ver}
        if installable is not None:
            entry["installable"] = installable.get(normalize(name))
        out.append(entry)
    return out


def sendspin_requirement(text: str) -> str | None:
    """The sendspin requirement in a pyproject.toml ("sendspin==9.1.0"), or None."""
    m = _SENDSPIN_REQ_RE.search(text)
    return re.sub(r"\s+", "", m.group(1)) if m else None


def parse_update_conf(text: str) -> dict[str, str]:
    conf = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        conf[key.strip()] = value.strip().strip('"')
    return conf


# --------------------------------------------------------------------------- checks


def read_update_conf() -> dict[str, str]:
    try:
        return parse_update_conf(UPDATE_CONF.read_text())
    except OSError:
        return {}


def uv_path() -> str:
    return shutil.which("uv") or "/usr/local/bin/uv"


def check_system() -> dict[str, Any]:
    lock = f"-oDPkg::Lock::Timeout={APT_LOCK_WAIT_S}"
    run(["apt-get", "-qq", lock, "update"])
    out = run(["apt-get", "-qq", "-s", lock, "full-upgrade"], capture=True).stdout
    return {"packages": parse_apt_simulation(out), "reboot_required": REBOOT_REQUIRED.exists()}


def outdated_listing() -> list[dict[str, Any]]:
    out = run([uv_path(), "pip", "list", "--outdated", "--format", "json",
               "--python", str(VENV_PYTHON)], capture=True).stdout
    return json.loads(out or "[]")


def installable_upgrades() -> dict[str, str]:
    """What "Update sendspin-frame" would install now: a dry run of the `uv pip install
    --upgrade` of install.sh. Newer releases that another package doesn't allow (sendspin pins
    its own libraries) are left out, unlike in `uv pip list --outdated`."""
    proc = run([uv_path(), "pip", "install", "--dry-run", "--upgrade",
                "--python", str(VENV_PYTHON), str(APP_DIR)], capture=True)
    return parse_dry_run(f"{proc.stdout}\n{proc.stderr}")


def check_python(listing: list[dict[str, Any]],
                 installable: dict[str, str] | None = None) -> dict[str, Any]:
    try:
        pinned = exact_pins(requires(DIST_NAME))
    except PackageNotFoundError:
        pinned = set()
    return {"packages": outdated_python_packages(listing, pinned, installable)}


def check_sendspin(listing: list[dict[str, Any]], conf: dict[str, str],
                   installable: dict[str, str] | None = None) -> dict[str, Any]:
    """The Sendspin packages: installed and newest versions, how sendspin-frame pins sendspin
    now, and how the newest sendspin-frame on the update branch pins it (a newer pin there is
    what "Update sendspin-frame" would install)."""
    installed = {d.metadata["Name"]: d.version for d in distributions() if d.metadata["Name"]}
    try:
        required = next((r.split(";")[0].replace(" ", "") for r in requires(DIST_NAME) or []
                         if normalize(re.split(r"[\s=<>~!;\[]", r, maxsplit=1)[0]) == "sendspin"),
                        None)
    except PackageNotFoundError:
        required = None
    latest_required = None
    if conf.get("ORIGIN") and (SRC_DIR / ".git").is_dir():
        branch = conf.get("BRANCH") or "main"
        try:
            latest_required = sendspin_requirement(git("show", f"origin/{branch}:pyproject.toml"))
        except subprocess.CalledProcessError:
            pass
    return {"packages": sendspin_packages(installed, listing, installable), "required": required,
            "latest_required": latest_required}


def git(*args: str, capture: bool = True) -> str:
    return run(["git", "-C", str(SRC_DIR), *args], capture=capture).stdout.strip()


def sync_source(conf: dict[str, str]) -> None:
    """Make /usr/local/src/sendspin-frame a fresh copy of the branch we were installed from."""
    origin, branch = conf["ORIGIN"], conf.get("BRANCH") or "main"
    if not (SRC_DIR / ".git").is_dir():
        SRC_DIR.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "clone", "-q", "--branch", branch, origin, str(SRC_DIR)])
    else:
        git("remote", "set-url", "origin", origin)
        git("fetch", "-q", "origin", branch)


def check_app(conf: dict[str, str]) -> dict[str, Any] | None:
    if not conf.get("ORIGIN"):
        return None
    sync_source(conf)
    branch = conf.get("BRANCH") or "main"
    latest = git("rev-parse", "--short", f"origin/{branch}")
    installed = conf.get("COMMIT") or ""
    behind: int | None = None
    if installed:
        try:
            behind = int(git("rev-list", "--count", f"{installed}..origin/{branch}"))
        except (subprocess.CalledProcessError, ValueError):
            behind = None  # installed from a commit this remote doesn't know
    return {
        "installed": installed[:7] or None,
        "latest": latest,
        "behind": behind,
        "latest_change": git("log", "-1", "--format=%s", f"origin/{branch}"),
    }


def check() -> dict[str, Any]:
    report: dict[str, Any] = {"system": None, "python": None, "app": None, "sendspin": None,
                              "errors": []}
    conf = read_update_conf()
    listing: list[dict[str, Any]] | None = None
    installable: dict[str, str] | None = None

    def python() -> dict[str, Any]:
        nonlocal listing, installable
        listing = outdated_listing()
        try:
            installable = installable_upgrades()
        except (subprocess.CalledProcessError, OSError) as exc:
            # Without the dry run: count every newer release, as before.
            report["errors"].append(f"upgrades: {_error_text(exc)}")
        return check_python(listing, installable)

    def sendspin() -> dict[str, Any] | None:
        # After "app": that one fetches the newest sendspin-frame, for its sendspin pin.
        if listing is None:
            raise ValueError("no package listing (see the python error)")
        return check_sendspin(listing, conf, installable)

    for key, fn in (("system", check_system), ("python", python),
                    ("app", lambda: check_app(conf)), ("sendspin", sendspin)):
        try:
            report[key] = fn()
        except (subprocess.CalledProcessError, OSError, ValueError) as exc:
            report["errors"].append(f"{key}: {_error_text(exc)}")
    return report


def _error_text(exc: Exception) -> str:
    msg = str(exc)
    if isinstance(exc, subprocess.CalledProcessError):
        tail = (exc.stderr or exc.stdout or "").strip().splitlines()
        if tail:
            msg += f": {tail[-1].strip()}"
    return msg


# --------------------------------------------------------------------------- updates


def update_system() -> None:
    lock = f"-oDPkg::Lock::Timeout={APT_LOCK_WAIT_S}"
    # -q (not -qq): no progress bars, but the "Get / Unpacking / Setting up" lines stay, for
    # the live view on the screen.
    log("==> apt-get update")
    run(["apt-get", "-q", lock, "update"])
    log("==> apt-get full-upgrade")
    run(["apt-get", "-y", "-q", lock, "-o", "Dpkg::Options::=--force-confdef",
         "-o", "Dpkg::Options::=--force-confold", "full-upgrade"])
    log("==> apt-get autoremove")
    run(["apt-get", "-y", "-q", lock, "autoremove"])
    if REBOOT_REQUIRED.exists():
        log("A reboot is required to finish this update.")


def update_app() -> None:
    conf = read_update_conf()
    if conf.get("ORIGIN"):
        branch = conf.get("BRANCH") or "main"
        log(f"==> Fetching {conf['ORIGIN']} ({branch}) into {SRC_DIR}")
        sync_source(conf)
        git("checkout", "-q", "-B", branch, f"origin/{branch}")
        git("reset", "-q", "--hard", f"origin/{branch}")
        log(f"==> Running install.sh (now at {git('rev-parse', '--short', 'HEAD')})")
        # Installs new dependencies, upgrades the Python packages, restarts the service.
        run(["bash", str(SRC_DIR / "install.sh")], cwd=SRC_DIR)
    else:
        log("==> No git origin recorded in update.conf: upgrading the Python packages only")
        run([uv_path(), "pip", "install", "--quiet", "--upgrade",
             "--python", str(VENV_PYTHON), str(APP_DIR)])
        log(f"==> Restarting {SERVICE}")
        run(["systemctl", "restart", SERVICE])


def _unit_active() -> bool:
    """An update (system or app) is running right now."""
    proc = subprocess.run(["systemctl", "is-active", "--quiet", UNIT], check=False)
    return proc.returncode == 0


def follow_journal(since: float) -> subprocess.Popen | None:
    """Copy the update unit's output since `since` (time.time()) to our stdout as it comes.

    Taken from the journal rather than piped, so the unit doesn't depend on us: when
    sendspin-frame restarts during an "app" update, this process dies but the update goes on.
    """
    if not shutil.which("journalctl"):
        return None
    cmd = ["journalctl", f"_SYSTEMD_UNIT={UNIT}.service", "--follow", "--no-tail", "--quiet",
           "--no-pager", "--output", "cat", "--since", f"@{since:.6f}"]
    try:
        return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return None


def run_detached(action: str) -> int:
    """Run `action` as a transient systemd unit and wait for it; its output goes to the journal
    (and, while we wait, to our stdout)."""
    if not shutil.which("systemd-run"):
        print("systemd-run not found: updates need systemd", file=sys.stderr)
        return 1
    cmd = ["systemd-run", "--unit", UNIT, "--description", f"sendspin-frame update ({action})",
           "--wait", "--collect", "--quiet", "--property=Type=exec", "--property=Nice=10",
           "--setenv=PYTHONUNBUFFERED=1",
           "--", sys.executable, "-I", "-m", "sendspin_frame.update_helper", "--detached", action]
    follower = follow_journal(time.time())
    try:
        proc = subprocess.run(cmd, check=False)
    finally:
        if follower is not None:
            time.sleep(1.0)  # let the last lines reach the journal and us
            follower.terminate()
            follower.wait()
    if proc.returncode:
        print(f"update '{action}' failed (exit {proc.returncode}); see "
              f"journalctl -u {UNIT}", file=sys.stderr)
    return proc.returncode


def main(argv: list[str] | None = None) -> int:
    args = [a for a in (sys.argv[1:] if argv is None else argv)]
    detached = "--detached" in args
    args = [a for a in args if a != "--detached"]
    if len(args) != 1 or args[0] not in ("check", "system", "app", "all", "reboot"):
        print("usage: sendspin-frame-update check|system|app|all|reboot", file=sys.stderr)
        return 2
    action = args[0]
    if os.geteuid() != 0:
        print("sendspin-frame-update must run as root", file=sys.stderr)
        return 1
    if action == "check":
        print(json.dumps(check()))
        return 0
    if action == "reboot":
        if shutil.which("systemd-run") and _unit_active():
            print("not restarting: an update is running", file=sys.stderr)
            return 1
        return subprocess.run(["systemctl", "reboot"], check=False).returncode
    if not detached:
        return run_detached(action)
    try:
        if action in ("system", "all"):
            update_system()
        if action in ("app", "all"):
            update_app()  # last: it restarts sendspin-frame
    except subprocess.CalledProcessError as exc:
        log(f"FAILED: {' '.join(exc.cmd)} exited with {exc.returncode}")
        return exc.returncode or 1
    log("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
