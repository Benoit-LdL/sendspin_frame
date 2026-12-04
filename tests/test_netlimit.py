"""Rate-limited downloads, held-back photo downloads and the audio buffer cap (WiFi-friendly)."""

import asyncio
import json
import time
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web

from sendspin_frame import netlimit
from sendspin_frame.config import FrameConfig, PhotosConfig
from sendspin_frame.photoframe import PhotoFrameFetcher

BODY = bytes(range(256)) * 800  # 200 kB


async def _serve(handler):
    app = web.Application()
    app.router.add_get("/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}"


def test_read_is_rate_limited():
    async def handler(_request):
        return web.Response(body=BODY)

    async def go():
        runner, base = await _serve(handler)
        timeout = aiohttp.ClientTimeout(total=30)
        try:
            async with netlimit.session(400, timeout) as s, s.get(base + "/x") as r:
                t0 = time.monotonic()
                data = await netlimit.read(r, 400)  # 200 kB at 400 kB/s: about 0.5 s
                slow = time.monotonic() - t0
            async with netlimit.session(0, timeout) as s, s.get(base + "/x") as r:
                t0 = time.monotonic()
                fast_data = await netlimit.read(r, 0)
                fast = time.monotonic() - t0
        finally:
            await runner.cleanup()
        assert data == fast_data == BODY
        assert 0.4 < slow < 3 and fast < 0.4

    asyncio.run(go())


def test_photo_download_waits_while_held():
    hits = []

    async def handler(_request):
        hits.append(time.monotonic())
        return web.Response(body=BODY, content_type="image/jpeg")

    async def go():
        runner, base = await _serve(handler)
        got = asyncio.Event()
        holds = [0.3, 0.2, 0.0]  # seconds asked to wait, one per call
        t0 = time.monotonic()
        fetcher = PhotoFrameFetcher(PhotosConfig(url=base + "/frame", download_kbps=0),
                                    lambda *a: got.set(),
                                    hold=lambda: holds.pop(0) if holds else 0.0)
        task = asyncio.create_task(fetcher.run())
        try:
            await asyncio.wait_for(got.wait(), 10)
        finally:
            task.cancel()
            await runner.cleanup()
        assert hits and hits[0] - t0 >= 0.45  # only after both holds

    asyncio.run(go())


def test_buffer_cap_in_client_hello(monkeypatch):
    from aiosendspin.models.player import ClientHelloPlayerSupport, SupportedAudioFormat
    from aiosendspin.models.types import AudioCodec

    from sendspin_frame import daemon

    fmt = SupportedAudioFormat(codec=AudioCodec.PCM, channels=2, sample_rate=44100, bit_depth=16)
    support = ClientHelloPlayerSupport(supported_formats=[fmt], buffer_capacity=32_000_000)
    captured = {}
    monkeypatch.setattr(daemon.daemon_mod, "SendspinClient",
                        lambda *a, **kw: captured.update(kw) or "client")
    monkeypatch.setattr(daemon.daemon_mod.SendspinDaemon, "_create_client",
                        lambda self: daemon.daemon_mod.SendspinClient(player_support=support,
                                                                      roles=[]))
    rt = SimpleNamespace(cfg=FrameConfig(), artwork_size=600, buffer_kb=1536,
                         client_created=False)
    monkeypatch.setattr(daemon.FrameDaemon, "runtime", rt, raising=False)
    d = daemon.FrameDaemon.__new__(daemon.FrameDaemon)
    assert d._create_client() == "client"
    assert rt.client_created
    assert captured["player_support"].buffer_capacity == 1536 * 1024
    assert captured["player_support"].supported_formats == [fmt]
    rt.buffer_kb = 0  # sendspin's own value
    d._create_client()
    assert captured["player_support"].buffer_capacity == 32_000_000


def test_photo_hold_rules():
    from sendspin_frame.daemon import PHOTO_HOLD_AFTER_STREAM_S, FrameRuntime

    rt = FrameRuntime(FrameConfig())
    assert rt._photo_hold() == 0  # idle: photos on screen
    rt._on_stream_start(None)
    assert 0 < rt._photo_hold() <= PHOTO_HOLD_AFTER_STREAM_S  # the buffer is filling
    rt._stream_started_at -= PHOTO_HOLD_AFTER_STREAM_S
    rt._playback, rt._music_screen = "playing", "cover"
    assert rt._photo_hold() > 0  # the photo isn't visible
    rt._music_screen = "photos"
    assert rt._photo_hold() == 0  # slideshow during music


def test_audio_buffer_entity_and_restart(tmp_path, monkeypatch):
    from sendspin_frame import daemon
    from sendspin_frame.config import MqttConfig
    from sendspin_frame.mqtt import MqttBridge, make_buffer_entity

    rt = daemon.FrameRuntime(FrameConfig())
    rt.state_dir = tmp_path
    e = make_buffer_entity(lambda: rt.buffer_kb, rt.set_buffer_kb)
    bridge = MqttBridge(MqttConfig(host="x"), "TV", [e])
    p = json.loads(bridge.discovery_payload(e))
    assert bridge.discovery_topic(e) == "homeassistant/select/tv/audio_buffer/config"
    assert p["command_topic"] == "sendspin_frame/tv/audio_buffer/set"
    assert p["options"][0] == "256 kB" and p["options"][-1] == "Sendspin default (32 MB)"
    assert e.restorable and e.state_payload() == "1536 kB"
    assert e.parse("3072 kB") == 3072 and e.parse("Sendspin default (32 MB)") == 0
    # The retained state of the former number entity: the closest choice.
    assert e.parse("3072.0") == 3072 and e.parse("3000") == 3072
    with pytest.raises(ValueError):
        e.parse("lots")
    # A configured value outside the list becomes a choice too, in size order.
    odd = make_buffer_entity(lambda: 1000, lambda _kb: None)
    labels = list(odd.to_payload.values())
    assert labels.index("1000 kB") == labels.index("768 kB") + 1
    assert odd.state_payload() == "1000 kB"

    kills = []
    monkeypatch.setattr(daemon.os, "kill", lambda *a: kills.append(a))

    async def go():
        # Before the player connected (e.g. restored from MQTT at start-up): no restart.
        e.set(2048)
        assert rt.buffer_kb == 2048 and not rt.planned_restart
        assert (tmp_path / daemon.BUFFER_FILE).read_text().strip() == "2048"
        # Once connected, a change restarts sendspin-frame (after a short delay).
        rt.client_created = True
        e.set(2048)  # unchanged: nothing
        assert not rt.planned_restart
        e.set(4096)
        assert rt.planned_restart
        await asyncio.sleep(daemon.RESTART_DELAY_S + 0.2)
        assert kills and kills[0][1] == daemon.signal.SIGTERM

    asyncio.run(go())
    # The next start picks up the saved value.
    rt2 = daemon.FrameRuntime(FrameConfig())
    rt2.state_dir = tmp_path
    rt2._load_buffer_kb()
    assert rt2.buffer_kb == 4096


def test_planned_restart_exit_code(monkeypatch):
    from sendspin_frame import daemon

    async def upstream_run(self):
        return 0

    async def nothing(*_a):
        return None

    rt = daemon.FrameRuntime(FrameConfig())
    monkeypatch.setattr(rt, "start", nothing)
    monkeypatch.setattr(rt, "stop", nothing)
    monkeypatch.setattr(daemon.daemon_mod.SendspinDaemon, "run", upstream_run)
    monkeypatch.setattr(daemon.FrameDaemon, "runtime", rt, raising=False)
    d = daemon.FrameDaemon.__new__(daemon.FrameDaemon)
    d._args = SimpleNamespace(settings=None)
    assert asyncio.run(d.run()) == 0
    rt.planned_restart = True
    assert asyncio.run(d.run()) == daemon.RESTART_EXIT_CODE
