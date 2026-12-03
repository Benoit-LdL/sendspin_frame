"""Fast tests that need no screen, audio device or server."""

from __future__ import annotations

import time
from datetime import UTC, datetime

import numpy as np
import pytest
from PIL import Image

from sendspin_frame.config import load_config
from sendspin_frame.screen import decode_artwork, trim_letterbox
from sendspin_frame.display import FramebufferDisplay
from sendspin_frame.photoframe import image_url
from sendspin_frame.renderer import Renderer, ellipsize, fmt_time, wrap
from sendspin_frame.state import Photo, SharedState, Track


def test_config_roundtrip(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[sendspin]\nname = "Kitchen"\nextra_args = ["--static-delay-ms", "50"]\n'
                 '[display]\nrotate = 90\n[photos]\nurl = "https://x/apps/photo_frames/abc"\n')
    cfg = load_config(str(p))
    assert cfg.sendspin.name == "Kitchen"
    assert cfg.sendspin.extra_args == ["--static-delay-ms", "50"]
    assert cfg.display.rotate == 90
    assert cfg.photos.url.endswith("abc")


def test_config_rejects_bad_values(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[display]\nrotate = 45\n")
    with pytest.raises(ValueError):
        load_config(str(p))


def test_example_config_loads():
    load_config("config.example.toml")


def test_track_position_extrapolates_and_pauses():
    t = Track(progress_ms=10_000, duration_ms=60_000, speed=1000, anchor_mono=100.0)
    assert t.position_ms(102.5) == 12_500
    assert Track(progress_ms=10_000, speed=0, anchor_mono=100.0).position_ms(150) == 10_000
    assert t.position_ms(1000) == 60_000  # clamped to duration


def test_text_helpers():
    r = Renderer(load_config(None), (800, 480))
    font = r.fonts.get("bold", 30)
    assert ellipsize("x" * 500, font, 200).endswith("…")
    lines = wrap("word " * 100, font, 300, 2)
    assert len(lines) == 2 and lines[-1].endswith("…")
    assert fmt_time(3_725_000) == "1:02:05" and fmt_time(65_000) == "1:05"


@pytest.mark.parametrize("size", [(800, 480), (1024, 600), (720, 1280)])
def test_scenes_render(size):
    r = Renderer(load_config(None), size)
    now = time.monotonic()
    t = Track(title="Song", artist="Artist", album="Album", progress_ms=1000,
              duration_ms=200_000, anchor_mono=now)
    art = Image.new("RGB", (300, 300), (200, 40, 40))
    for scene in (r.now_playing(t, art, 1, lambda: False), r.now_playing(t, None, 0, lambda: True),
                  r.photo(Photo(Image.new("RGB", (640, 480), (10, 120, 200)), place="Here")),
                  r.clock(False, None)):
        assert scene.frame(now).size == size
        if scene.dyn_box:
            region, box = scene.dynamic_region(now)
            assert region.size == (box[2] - box[0], box[3] - box[1])


def test_rgb565_conversion():
    d = FramebufferDisplay.__new__(FramebufferDisplay)
    d.bpp, d.phys_w, d.phys_h, d._dither_img = 16, 8, 8, None
    px = np.frombuffer(d._convert(Image.new("RGB", (8, 8), (255, 128, 7)), 0, fast=True), "<u2")
    assert (px == ((255 >> 3) << 11 | (128 >> 2) << 5 | (7 >> 3))).all()
    white = np.frombuffer(d._convert(Image.new("RGB", (8, 8), (255, 255, 255))), "<u2")
    assert (white == 0xFFFF).all()
    d.bpp = 32
    assert d._convert(Image.new("RGB", (1, 1), (1, 2, 3))) == b"\x03\x02\x01\x00"


def test_trim_letterbox():
    img = Image.new("RGB", (300, 300), (0, 0, 0))
    img.paste((180, 90, 60), (50, 0, 250, 300))
    assert trim_letterbox(img).size == (200, 300)
    full = Image.new("RGB", (300, 300), (180, 90, 60))
    assert trim_letterbox(full).size == (300, 300)


def test_decode_artwork_downscales_big_covers():
    import io
    buf = io.BytesIO()
    Image.new("RGB", (3000, 3000), (200, 120, 40)).save(buf, "JPEG")
    img = decode_artwork(buf.getvalue(), 600)
    assert img is not None and max(img.size) <= 600
    assert decode_artwork(b"not an image", 600) is None


def test_photoframe_url():
    assert image_url("https://c/apps/photo_frames/abc/") == "https://c/apps/photo_frames/abc/image"
    assert image_url("https://c/apps/photo_frames/abc/image") == "https://c/apps/photo_frames/abc/image"


def test_music_screen_setting_picks_photos_or_cover():
    from sendspin_frame.config import FrameConfig
    from sendspin_frame.display import PngDisplay
    from sendspin_frame.engine import Engine
    from sendspin_frame.state import SharedState

    state = SharedState()
    engine = Engine(FrameConfig(), state, PngDisplay("/dev/null", 320, 180))
    state.set_connection(True, "MA")
    state.set_track(Track(title="T", artist="A"))
    state.set_playback("playing")
    now = time.monotonic()
    assert engine._mode(state.snapshot(), now) == "np"
    state.set_music_screen("photos")
    assert engine._mode(state.snapshot(), now) == "np"  # no photo yet: keep the cover
    state.set_photo(Photo(Image.new("RGB", (32, 18)), serial=1))
    assert engine._mode(state.snapshot(), now) == "photo"
    state.set_music_screen("cover")
    assert engine._mode(state.snapshot(), now) == "np"


def test_pixel_shift_stays_within_bounds_and_moves():
    from sendspin_frame.engine import pixel_shift_offset

    assert pixel_shift_offset(0, 180, 1e9) == (0, 0)
    offsets = {pixel_shift_offset(6, 180, i * 180.0) for i in range(16)}
    assert len(offsets) >= 12
    assert all(abs(dx) <= 6 and abs(dy) <= 6 for dx, dy in offsets)


def test_pixel_shift_moves_picture_and_partial_updates():
    from sendspin_frame.config import FrameConfig
    from sendspin_frame.display import Display
    from sendspin_frame.engine import Engine
    from sendspin_frame.state import SharedState

    class Capture(Display):
        width, height = 40, 20

        def __init__(self):
            self.last = None

        def show(self, img, box=None, fast=False):
            self.last = (img.copy(), box)

    cfg = FrameConfig()
    cfg.display.transition_ms = 0
    disp = Capture()
    engine = Engine(cfg, SharedState(), disp)
    engine._offset = (3, -2)
    frame = Image.new("RGB", (40, 20), (255, 255, 255))
    engine._show_full(frame)
    engine._frame = frame
    shown, _ = disp.last
    assert shown.getpixel((0, 10)) == (0, 0, 0)  # uncovered edge is black
    assert shown.getpixel((20, 10)) == (255, 255, 255)
    assert shown.getpixel((20, 19)) == (0, 0, 0)  # moved up by 2


def test_mqtt_discovery_payload():
    import json

    from sendspin_frame.config import MqttConfig
    from sendspin_frame.mqtt import MqttBridge, make_entities, node_id

    assert node_id("Living Room TV!") == "living_room_tv"
    got = {}
    ents = make_entities(lambda: "cover", lambda v: got.update(screen=v),
                         lambda: False, lambda v: got.update(stats=v),
                         lambda: "", lambda v: got.update(url=v))
    b = MqttBridge(MqttConfig(host="x"), "TV", ents)
    sel, sw, txt = ents
    p = json.loads(b.discovery_payload(sel))
    assert p["command_topic"] == "sendspin_frame/tv/music_screen/set"
    assert p["options"] == ["Cover art", "Photo slideshow"]
    assert b.discovery_topic(sel) == "homeassistant/select/tv/music_screen/config"
    p = json.loads(b.discovery_payload(sw))
    assert (p["payload_on"], p["payload_off"]) == ("ON", "OFF")
    assert b.discovery_topic(sw) == "homeassistant/switch/tv/show_stats/config"
    assert sel.parse("Photo slideshow") == "photos" and sw.parse("ON") is True
    p = json.loads(b.discovery_payload(txt))
    assert b.discovery_topic(txt) == "homeassistant/text/tv/photos_url/config"
    assert p["command_topic"] == "sendspin_frame/tv/photos_url/set"
    assert p["entity_category"] == "config" and p["max"] == 255
    url = "https://cloud.example.com/apps/photo_frames/abc"
    assert txt.parse(f" {url}\n") == url and txt.restorable


def test_sysstats_reads_proc(tmp_path):
    from sendspin_frame.sysstats import StatsReader

    (tmp_path / "proc").mkdir()
    stat = tmp_path / "proc" / "stat"
    stat.write_text("cpu  100 0 100 800 0 0 0 0 0 0\n")
    (tmp_path / "proc" / "meminfo").write_text(
        "MemTotal:  1000 kB\nMemFree: 100 kB\nMemAvailable:  750 kB\n")
    therm = tmp_path / "sys" / "class/thermal/thermal_zone0"
    therm.mkdir(parents=True)
    (therm / "temp").write_text("52300\n")
    r = StatsReader(str(tmp_path / "proc"), str(tmp_path / "sys"))
    stat.write_text("cpu  150 0 150 900 0 0 0 0 0 0\n")  # 100 busy of 200 ticks
    s = r.read()
    assert (round(s.cpu_pct), round(s.ram_pct), round(s.temp_c)) == (50, 25, 52)
    assert s.items() == (("cpu", "50%"), ("ram", "25%"), ("temp", "52°C"))
    # On WiFi (the default route's interface is in /proc/net/wireless): the quality too.
    (tmp_path / "proc" / "net").mkdir()
    (tmp_path / "proc" / "net" / "route").write_text(
        "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
        "wlan0\t00000000\t0102A8C0\t0003\t0\t0\t600\t00000000\n")
    (tmp_path / "proc" / "net" / "wireless").write_text(
        "Inter-| sta-|   Quality        |   Discarded packets\n"
        " face | tus | link level noise |  nwid  crypt   frag\n"
        " wlan0: 0000   51.  -59.  -256        0      0      0\n")
    assert r.read().items()[-2:] == (("temp", "52°C"), ("wifi", "82%"))


def test_sysstats_details_and_mqtt_sensors(tmp_path):
    import json

    from sendspin_frame.config import MqttConfig
    from sendspin_frame.mqtt import MqttBridge, make_stats_entities
    from sendspin_frame.sysstats import StatsReader

    proc, sys = tmp_path / "proc", tmp_path / "sys"
    (proc / "net").mkdir(parents=True)
    (proc / "stat").write_text("cpu  100 0 100 800 0 0 0 0 0 0\n")
    (proc / "meminfo").write_text("MemTotal:  4096 kB\nMemAvailable:  2048 kB\n")
    (proc / "uptime").write_text("11584.61 40000.00\n")
    (proc / "net" / "route").write_text(
        "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
        "eth0\t00000000\t0101A8C0\t0003\t0\t0\t700\t00000000\n"
        "wlan0\t00000000\t0101A8C0\t0003\t0\t0\t600\t00000000\n"
        "wlan0\t0001A8C0\t00000000\t0001\t0\t0\t600\t00FFFFFF\n")
    (proc / "net" / "wireless").write_text(
        "Inter-| sta-|   Quality        |   Discarded packets\n"
        " face | tus | link level noise |  nwid  crypt\n"
        " wlan0: 0000   64.  -46.  -256        0      0\n")
    (sys / "class/thermal/thermal_zone0").mkdir(parents=True)
    (sys / "class/thermal/thermal_zone0/temp").write_text("25899\n")
    (sys / "class/net/wlan0").mkdir(parents=True)
    (sys / "class/net/wlan0/address").write_text("d8:3a:dd:00:11:22\n")
    (sys / "devices/system/cpu/cpu0/cpufreq").mkdir(parents=True)
    (sys / "devices/system/cpu/cpu0/cpufreq/scaling_cur_freq").write_text("2400000\n")

    reader = StatsReader(str(proc), str(sys))
    (proc / "stat").write_text("cpu  150 0 150 900 0 0 0 0 0 0\n")
    d = reader.details()
    d.pop("ip_address")  # depends on the machine running the test
    boot = datetime.fromisoformat(d.pop("uptime"))
    assert abs(boot.timestamp() - (time.time() - 11584)) < 5 and boot.utcoffset() is not None
    assert d == {"cpu_temperature": 25.9, "cpu_frequency": 2400.0, "cpu_use": 50.0,
                 "ram_use": 50.0, "free_memory": 2.0,
                 "mac_address": "d8:3a:dd:00:11:22", "wifi_signal": -46.0}
    # A few seconds of jitter isn't a new value; the clock being set (NTP after boot) is.
    reader._boot += 7
    kept = reader._boot
    assert reader.details()["uptime"] == datetime.fromtimestamp(
        kept, UTC).isoformat(timespec="seconds")
    reader._boot -= 3600
    reader.details()
    assert abs(reader._boot - (time.time() - 11584)) < 5

    empty = StatsReader(str(tmp_path / "none"), str(tmp_path / "none")).details()
    assert set(empty) == set(d) | {"ip_address", "uptime"} and not any(empty.values())

    d["loop_time"], d["reset_reason"] = 2.5, "Pi restarted"
    ents = make_stats_entities(d.get)
    assert {e.key for e in ents} == set(empty) | {"loop_time", "reset_reason"}
    by_key = {e.key: e for e in ents}
    b = MqttBridge(MqttConfig(host="x"), "TV", ents)
    p = json.loads(b.discovery_payload(by_key["wifi_signal"]))
    assert p["state_topic"] == "sendspin_frame/tv/wifi_signal" and "command_topic" not in p
    assert (p["unit_of_measurement"], p["device_class"]) == ("dBm", "signal_strength")
    assert p["entity_category"] == "diagnostic"
    assert "unit_of_measurement" not in json.loads(b.discovery_payload(by_key["mac_address"]))
    assert by_key["wifi_signal"].state_payload() == "-46.0"
    assert by_key["ip_address"].state_payload() is None  # unknown: nothing published
    p = json.loads(b.discovery_payload(by_key["uptime"]))
    assert p["device_class"] == "timestamp" and "state_class" not in p
    assert "unit_of_measurement" not in p
    p = json.loads(b.discovery_payload(by_key["loop_time"]))
    assert (p["unit_of_measurement"], p["device_class"]) == ("ms", "duration")
    assert p["suggested_display_precision"] == 1
    assert by_key["reset_reason"].state_payload() == "Pi restarted"


def test_mqtt_media_sensors_and_restart_button():
    import json

    from sendspin_frame.config import MqttConfig
    from sendspin_frame.mqtt import MqttBridge, make_media_entities, make_restart_entity

    media = {"track_title": "湘南ビーチFM", "artist": "", "album": "78.9 | 湘南ビーチFM (Jazz)",
             "pairing_code": None}
    pressed = []
    ents = make_media_entities(media.get) + [make_restart_entity(lambda: pressed.append(1))]
    by_key = {e.key: e for e in ents}
    b = MqttBridge(MqttConfig(host="x"), "TV", ents)
    p = json.loads(b.discovery_payload(by_key["track_title"]))
    assert p["name"] == "Track title" and p["state_topic"] == "sendspin_frame/tv/track_title"
    assert "entity_category" not in p  # with the controls, not under Diagnostic
    assert by_key["album"].state_payload() == "78.9 | 湘南ビーチFM (Jazz)"
    assert by_key["artist"].state_payload() == ""  # empty, as on ESPHome
    assert by_key["pairing_code"].state_payload() == "None"  # Home Assistant: unknown
    media["pairing_code"] = "123 456"
    assert by_key["pairing_code"].state_payload() == "123 456"
    p = json.loads(b.discovery_payload(by_key["restart"]))
    assert b.discovery_topic(by_key["restart"]) == "homeassistant/button/tv/restart/config"
    assert (p["device_class"], p["entity_category"]) == ("restart", "config")
    assert p["command_topic"] == "sendspin_frame/tv/restart/set" and "state_topic" not in p


def test_run_record_reset_reason(tmp_path):
    from sendspin_frame.sysstats import RunRecord

    boot = tmp_path / "boot_id"
    path = tmp_path / "state" / "run.json"

    def start(boot_id: str, version: str = "v1") -> tuple[RunRecord, str]:
        boot.write_text(boot_id + "\n")
        r = RunRecord(path, version, str(boot))
        return r, r.start()

    r, why = start("a")
    assert why == "First start"
    r.stopped()
    assert start("a")[1] == "sendspin-frame restarted"  # ...and this run never stops
    r, why = start("a")
    assert why == "sendspin-frame crashed"
    r.stopped()
    r, why = start("a", "v2")
    assert why == "sendspin-frame updated"
    r.stopped()
    r, why = start("b", "v2")
    assert why == "Pi restarted"
    assert start("c", "v2")[1] == "Power loss or crash"
    r, _ = start("c", "v2")
    r.restart_requested()
    r.stopped()
    assert start("d", "v2")[1] == "Restart from Home Assistant"
    r, _ = start("d", "v2")
    r.restart_requested()
    r.restart_requested(False)  # the reboot failed
    r.stopped()
    assert start("e", "v2")[1] == "Pi restarted"
    path.write_text("not json")
    assert start("e", "v2")[1] == "First start"


def test_loop_timer_reports_the_worst_delay():
    import asyncio

    from sendspin_frame.sysstats import LoopTimer

    t = LoopTimer()
    assert t.take() is None
    t.add(1.26)
    t.add(-0.2)
    t.add(0.5)
    assert t.take() == 1.3 and t.take() is None
    t.add(-0.3)
    assert t.take() == 0.0

    async def blocked() -> float | None:
        t.TICK_S = 0.01
        task = asyncio.create_task(t.run())
        await asyncio.sleep(0.02)
        time.sleep(0.1)  # holds the loop up
        await asyncio.sleep(0.03)
        task.cancel()
        return t.take()

    assert asyncio.run(blocked()) >= 50


def _capture_engine(size=(640, 360)):
    from sendspin_frame.config import FrameConfig
    from sendspin_frame.display import Display
    from sendspin_frame.engine import Engine

    class Capture(Display):
        width, height = size

        def __init__(self):
            self.boxes = []

        def show(self, img, box=None, fast=False):
            self.boxes.append(box)

    cfg = FrameConfig()
    cfg.display.transition_ms = 0
    disp = Capture()
    state = SharedState()
    return Engine(cfg, state, disp), state, disp


def test_stats_overlay_toggles_on_and_off():
    engine, state, disp = _capture_engine()
    engine._tick()  # idle clock screen
    box = engine.renderer.corner_box()
    before = engine._frame.crop(box)
    state.set_show_stats(True)
    engine._tick()
    with_stats = engine._frame.crop(box)
    assert disp.boxes[-1] == box  # only the corner was redrawn
    assert before.tobytes() != with_stats.tobytes()
    state.set_show_stats(False)
    engine._tick()
    assert engine._frame.crop(box).tobytes() == before.tobytes()


def test_corner_update_lines_and_live_view():
    engine, state, disp = _capture_engine()
    engine._tick()
    r = engine.renderer
    box = r.corner_box()
    assert box[2] <= r.popup_box()[0]  # left half: never under the popups or the badge
    clean = engine._corner_bg.tobytes()
    # Without the stats: only the sendspin-frame notice.
    state.set_updates("Updates: sendspin-frame 2", "Updates: sendspin-frame 2  ·  system 5")
    engine._tick()
    assert engine._corner == (None, (), "Updates: sendspin-frame 2", None)
    assert disp.boxes[-1] == box and engine._frame.crop(box).tobytes() != clean
    # With the stats: every available update, under them.
    state.set_show_stats(True)
    engine._tick()
    stats, sync, line, console = engine._corner
    assert sync == ()  # no sync numbers yet
    assert stats and line == "Updates: sendspin-frame 2  ·  system 5" and console is None
    # A running update: the live view replaces the line, the stats stay.
    lines = tuple(f"Unpacking package-{i} ..." for i in range(20))
    state.set_updates(None, "Updating system packages…",
                      ("running", "Updating system packages…", lines))
    engine._tick()
    assert engine._corner[0] == stats and engine._corner[2] is None
    shown = engine._frame.crop(box)
    # A new scene keeps the corner.
    state.set_connection(True, "MA")
    engine._tick()
    time.sleep(0.3)  # the engine waits a moment before it builds a new scene
    engine._tick()
    assert engine._scene.key[1] is True
    assert engine._frame.crop(box).tobytes() != engine._corner_bg.tobytes()
    state.set_show_stats(False)
    state.set_updates(None)
    engine._tick()
    assert engine._frame.crop(box).tobytes() == engine._corner_bg.tobytes()
    assert shown.size == (box[2], box[3])


def test_corner_fits_portrait_and_small_screens():
    from sendspin_frame.config import FrameConfig
    from sendspin_frame.renderer import CONSOLE_MAX_LINES, Renderer

    for size in ((320, 240), (1080, 1920), (3840, 2160)):
        r = Renderer(FrameConfig(), size)
        box = r.corner_box()
        assert box[3] <= size[1]
        region = Image.new("RGB", box[2:], (200, 200, 200))
        r.draw_corner(region, (("cpu", "12%"), ("ram", "40%"), ("temp", "48°C"), ("wifi", "70%")),
                      ["Sync +1.0 ms   speed +0.10%   buffer 4.8 s",
                       "clock ±0.4 ms   ping 14 ms (max 350)",
                       "underruns 12 (3/min)   resyncs 4 (2/min)   queue 3",
                       "Updates: system 3"],
                      ("failed", "System package update failed",
                       tuple("x" * 300 for _ in range(CONSOLE_MAX_LINES + 3))))
        assert region.getpixel((box[2] - 1, box[3] - 1)) == (200, 200, 200)


def test_photo_status_badge_follows_connection():
    from sendspin_frame.config import FrameConfig
    from sendspin_frame.renderer import STATUS_ERROR, STATUS_OK, Renderer, status_badge

    r = Renderer(FrameConfig(), (640, 360))
    photo = Photo(Image.new("RGB", (640, 360), (128, 128, 128)), serial=1)
    on, off = r.photo(photo, True), r.photo(photo, False)
    assert on.key != off.key  # the screen is redrawn when the connection changes
    colors = {c for _, c in status_badge(40, True).getcolors(4096)}
    assert any(c[:3] == STATUS_OK for c in colors)
    colors = {c for _, c in status_badge(40, False).getcolors(4096)}
    assert any(c[:3] == STATUS_ERROR for c in colors)


def test_cover_screen_shows_status_badge():
    from sendspin_frame.config import FrameConfig
    from sendspin_frame.renderer import Renderer

    r = Renderer(FrameConfig(), (640, 360))
    t = Track(title="Song", artist="Artist")
    on, off = (r.now_playing(t, None, 0, lambda: False, None, c) for c in (True, False))
    assert on.key != off.key  # the screen is redrawn when the connection changes
    bx, by, bx1, by1 = r.badge_box()
    centre = ((bx + bx1) // 2, (by + by1) // 2)
    assert on.base.crop(r.badge_box()).tobytes() != off.base.crop(r.badge_box()).tobytes()
    none = r.now_playing(t, None, 0, lambda: False)
    assert none.base.getpixel(centre) != on.base.getpixel(centre)


def test_pairing_code_takes_over_the_screen():
    from sendspin_frame.config import FrameConfig
    from sendspin_frame.display import PngDisplay
    from sendspin_frame.engine import Engine

    state = SharedState()
    engine = Engine(FrameConfig(), state, PngDisplay("/dev/null", 320, 180))
    now = time.monotonic()
    assert engine._mode(state.snapshot(), now) == "clock"
    state.set_pairing_code("123 456")
    assert engine._mode(state.snapshot(), time.monotonic()) == "pairing"
    assert engine._build("pairing", state.snapshot()).key[1] == "123 456"
    state.set_pairing_code(None)
    assert engine._mode(state.snapshot(), time.monotonic()) == "clock"


def test_now_playing_popup_on_photos_scrolls_long_text():
    from sendspin_frame.config import FrameConfig
    from sendspin_frame.display import Display
    from sendspin_frame.engine import Engine

    class Capture(Display):
        width, height = 640, 360

        def __init__(self):
            self.boxes = []

        def show(self, img, box=None, fast=False):
            self.boxes.append(box)

    cfg = FrameConfig()
    cfg.display.transition_ms = 0
    disp = Capture()
    state = SharedState()
    engine = Engine(cfg, state, disp)
    state.set_photo(Photo(Image.new("RGB", (640, 360), (128, 128, 128)), serial=1))
    state.set_connection(True, "MA")
    engine._tick()  # idle photos: no popup
    assert engine._popup is None
    pbox = engine.renderer.popup_box()
    empty = engine._frame.crop(pbox).tobytes()

    state.set_music_screen("photos")
    state.set_track(Track(title="Short", artist="A"))
    state.set_playback("playing")
    engine._tick()
    popup = engine._popup
    assert popup is not None and not popup.scrolls
    assert engine._frame.crop(pbox).tobytes() != empty
    assert disp.boxes[-1] == pbox  # only the popup was redrawn

    state.set_track(Track(title="A Really Quite Long Song Title That Will Never Fit (Live)",
                          artist="Some Artist featuring Another Artist"))
    engine._tick()
    popup = engine._popup
    assert popup.scrolls
    t0 = popup.start
    assert popup.offset(t0) == 0 and popup.next_change(t0) == pytest.approx(popup.REST_S)
    later = t0 + popup.REST_S + 1
    assert popup.offset(later) > 0
    assert popup.draw(t0).tobytes() != popup.draw(later).tobytes()

    state.set_playback("paused")
    engine._tick()
    assert engine._popup.offset(later) == 0  # paused: no scrolling

    state.set_playback("stopped")
    state.set_track(None)
    engine._tick()
    assert engine._popup is None
    assert engine._frame.crop(pbox).tobytes() == empty


def test_popup_text_and_media_kind():
    from sendspin_frame.engine import popup_text
    from sendspin_frame.state import MediaInfo

    song = Track(title="Song", artist="Band", album="Album", duration_ms=200_000)
    assert popup_text(song, None) == ("Song  ·  Band  ·  Album", "music")
    stream = Track(title="Song", artist="Band", album="Studio Brussel")
    assert popup_text(stream, None)[1] == "radio"  # no length: guessed to be radio
    assert popup_text(stream, MediaInfo("radio", "Studio Brussel")) == (
        "Studio Brussel  ·  Song  ·  Band", "radio")
    ep = Track(title="Episode 1", artist="The Show")
    assert popup_text(ep, MediaInfo("podcast", "The Show")) == ("The Show  ·  Episode 1", "podcast")
    book = Track(title="Dune", artist="Frank Herbert", duration_ms=1)
    assert popup_text(book, MediaInfo("audiobook", "Dune")) == ("Dune", "audiobook")


def test_music_assistant_api_parsing():
    from sendspin_frame.ma_api import api_url, find_player, media_from_player, media_from_queue
    from sendspin_frame.state import MediaInfo

    assert api_url("", "ws://10.0.0.5:8927/sendspin") == "ws://10.0.0.5:8095/ws"
    assert api_url("http://ma.local:8095", "") == "ws://ma.local:8095/ws"
    assert api_url("https://ma.example.com", "") == "wss://ma.example.com:8095/ws"
    assert api_url("", "") is None

    players = [
        {"player_id": "abc", "type": "protocol"},
        {"player_id": "up1234abcd", "type": "player",
         "output_protocols": [{"output_protocol_id": "abc"}]},
    ]
    assert find_player(players, "abc")["player_id"] == "up1234abcd"
    assert find_player(players[:1], "abc")["player_id"] == "abc"  # not wrapped yet
    assert find_player(players, "zzz") is None

    def queue(media_item):
        return {"queue_id": "q", "current_item": {"name": "Item", "media_item": media_item}}

    assert media_from_queue(queue({"media_type": "radio", "name": "Studio Brussel"})) == \
        MediaInfo("radio", "Studio Brussel")
    assert media_from_queue(queue({"media_type": "podcast_episode", "name": "Ep 1",
                                   "podcast": {"name": "The Show"}})) == \
        MediaInfo("podcast", "The Show")
    assert media_from_queue(queue({"media_type": "audiobook", "name": "Dune"})) == \
        MediaInfo("audiobook", "Dune")
    assert media_from_queue(queue({"media_type": "track", "name": "Song",
                                   "album": {"name": "Kid A"}})) == MediaInfo("music", "Kid A")
    assert media_from_queue(queue({"media_type": "track", "album": None})) == MediaInfo("music")
    assert media_from_queue({"current_item": None}) is None
    assert media_from_player({"current_media": {"media_type": "radio"}}) == MediaInfo("radio")
    assert media_from_player({"current_media": None}) is None


def test_sync_stats_lines():
    from sendspin_frame.syncstats import SyncStats

    s = SyncStats("PLAYING", 12.34, 4.8, 0.1, 0.4, 14, 350, 3, 12, 3, 4, 2)
    assert s.lines() == [
        "Sync +12.3 ms   speed +0.10%   buffer 4.8 s",
        "clock ±0.4 ms   ping 14 ms (max 350)",
        "underruns 12 (3/min)   resyncs 4 (2/min)   queue 3",
    ]
    idle = SyncStats(None, None, None, None, None, None, None, None, 0, 0, 0, 0)
    assert idle.lines()[0] == "Sendspin: no audio stream"


def test_sync_rows_in_corner():
    from sendspin_frame.syncstats import SyncStats

    engine, state, disp = _capture_engine()
    engine._tick()
    state.sync = SyncStats("PLAYING", 1.0, 2.0, 0.0, 0.3, 9, 9, 0, 0, 0, 0, 0)
    state.set_show_stats(True)
    engine._tick()
    stats, sync, line, console = engine._corner
    assert stats and len(sync) == 3 and sync[0].startswith("Sync +1.0 ms")
    box = engine.renderer.corner_box()
    assert disp.boxes[-1] == box


def test_sync_tracker_counts_player_warnings():
    import logging as _logging

    from sendspin_frame.syncstats import SyncTracker, _LogCounter

    t = SyncTracker()
    log = _logging.getLogger("test.sendspin.audio")
    log.setLevel(_logging.INFO)  # like the service; filters only see records that pass
    log.addFilter(_LogCounter(t))
    log.warning("Audio underflow detected; requesting re-anchor")
    log.info("Sync error %.1f ms too large; scheduling reanchor", 600.0)
    log.info("Stream STARTED")
    assert (t.underruns.total, t.reanchors.total) == (1, 1)
    assert t.snapshot(None, None).underruns_recent == 1
