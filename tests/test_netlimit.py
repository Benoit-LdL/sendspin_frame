"""Rate-limited downloads, held-back photo downloads and the audio buffer cap (WiFi-friendly)."""

import asyncio
import time
from types import SimpleNamespace

import aiohttp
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
    cfg = FrameConfig()
    monkeypatch.setattr(daemon.FrameDaemon, "runtime",
                        SimpleNamespace(cfg=cfg, artwork_size=600), raising=False)
    d = daemon.FrameDaemon.__new__(daemon.FrameDaemon)
    assert d._create_client() == "client"
    assert captured["player_support"].buffer_capacity == 1536 * 1024
    assert captured["player_support"].supported_formats == [fmt]
    cfg.sendspin.buffer_kb = 0  # sendspin's own value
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
