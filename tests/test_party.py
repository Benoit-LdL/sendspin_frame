"""The Party QR code: Music Assistant's Party plugin join link, drawn in the centre-right."""

from __future__ import annotations

import asyncio
import json
import time

import aiohttp
import pytest
from PIL import Image

from sendspin_frame.config import FrameConfig
from sendspin_frame.renderer import QR_DARK, Renderer, qr_modules
from sendspin_frame.state import Photo, QrCard, SharedState, Track

URL = "https://app.music-assistant.io/?remote_id=ABCDEFGHIJKLMNOP&join=AbCdEf12"
PARTY = QrCard(URL, "Birthday party", "Scan to add your songs to the queue")
SIZES = [(320, 240), (800, 480), (1920, 1080), (1080, 1920)]


def _overlap(a, b) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


@pytest.mark.parametrize("size", SIZES)
def test_party_card_sits_centre_right_clear_of_the_rest(size):
    W, H = size
    r = Renderer(FrameConfig(), size)
    for party in (PARTY, QrCard(None, "Party QR code", "Turn on guest access in the Party plugin")):
        box = r.qr_box((party,))
        x0, y0, x1, y1 = box
        assert 0 <= x0 and x1 <= W and 0 <= y0 and y1 <= H
        assert x0 >= W // 2 and abs((y0 + y1) - H) <= 1  # right half, centred vertically
        assert not _overlap(box, r.badge_box()) and not _overlap(box, r.popup_box())
        assert not _overlap(box, r.corner_box())  # the stats / updates corner


@pytest.mark.parametrize("size", SIZES)
def test_layouts_make_room_for_the_code(size):
    r = Renderer(FrameConfig(), size)
    box = r.qr_box((PARTY,))
    now = time.monotonic()
    track = Track(title="A Really Quite Long Song Title That Needs To Wrap (Live)",
                  artist="Artist", album="Album", progress_ms=1000, duration_ms=200_000,
                  anchor_mono=now)
    np = r.now_playing(track, None, 0, lambda: False, None, True, (PARTY,))
    assert not _overlap(np.dyn_box, box)  # the progress bar never draws over the card
    assert np.key != r.now_playing(track, None, 0, lambda: False, None, True).key
    clock = r.clock(True, "MA", (PARTY,))
    assert clock.dyn_box[2] <= box[0]  # the clock is centred left of the card
    photo = r.photo(Photo(Image.new("RGB", size, (90, 90, 90)), serial=1), True, (PARTY,))
    for scene in (np, clock, photo):
        frame = scene.frame(now)
        assert frame.size == size
        card = frame.crop(box)
        assert QR_DARK in {c for _, c in card.getcolors(1 << 20)}


def test_qr_code_is_drawn_crisp_and_complete():
    r = Renderer(FrameConfig(), (1920, 1080))
    party = QrCard(URL)  # no title or text: everything dark in the card is the code
    base = Image.new("RGB", r.size, (40, 40, 40))
    r.draw_qr_cards(base, (party,))
    side, (box,) = r._qr_column((party,))
    pad = r._card_layout(party, side)[0]
    bx0, by0, bx1, by1 = box
    # Inside the card's padding (its rounded corners and shadow are dark too).
    card = base.crop((bx0 + pad, by0 + pad, bx1 - pad, by1 - pad)).convert("L")
    x0, y0, x1, y1 = card.point(lambda v: 255 if v < 128 else 0).getbbox()
    modules = qr_modules(URL)
    n = modules.width
    scale = (x1 - x0) / n
    assert scale == int(scale) and (y1 - y0) == n * scale  # whole pixels per module
    assert scale >= 8  # big enough to scan from across a room on a 1080p screen
    for my in range(n):
        for mx in range(n):
            px = card.getpixel((int(x0 + (mx + 0.5) * scale), int(y0 + (my + 0.5) * scale)))
            assert (px < 128) == (modules.getpixel((mx, my)) == 0)
    # Quiet zone: at least 4 modules of white around the code (with the padding).
    assert pad + x0 >= 4 * scale and pad + card.width - x1 >= 4 * scale


def _capture_engine(size=(640, 360)):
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
    state = SharedState()
    return Engine(cfg, state, Capture()), state


def _settle(engine):
    engine._tick()
    time.sleep(0.3)  # the engine waits a moment before it builds a new scene
    engine._tick()


def test_engine_shows_and_hides_the_code():
    engine, state = _capture_engine()
    engine._tick()
    box = engine.renderer.qr_box((PARTY,))
    plain = engine._frame.crop(box).tobytes()
    state.set_party(PARTY)
    _settle(engine)
    assert engine._scene.key[-1] == (PARTY,)
    assert engine._frame.crop(box).tobytes() != plain
    # A new link (the old one expired): drawn again.
    state.set_party(QrCard(URL.replace("AbCdEf12", "Zz99Yy88"), PARTY.title, PARTY.text))
    _settle(engine)
    assert engine._scene.key[-1][0].data.endswith("Zz99Yy88")
    state.set_party(None)
    _settle(engine)
    assert engine._scene.key[-1] == ()
    assert engine._frame.crop(box).tobytes() == plain


def test_code_keeps_the_screen_on():
    engine, state = _capture_engine()
    engine.cfg.idle.mode = "blank"
    now = time.monotonic()
    assert engine._mode(state.snapshot(), now) == "off"
    state.set_party(PARTY)
    assert engine._mode(state.snapshot(), now) == "clock"
    state.set_pairing_code("123 456")  # pairing still takes over
    assert engine._mode(state.snapshot(), time.monotonic()) == "pairing"


def test_party_switch_entity():
    from sendspin_frame.config import MqttConfig
    from sendspin_frame.mqtt import MqttBridge, make_party_entity

    got = []
    e = make_party_entity(lambda: False, got.append)
    b = MqttBridge(MqttConfig(host="x"), "TV", [e])
    p = json.loads(b.discovery_payload(e))
    assert b.discovery_topic(e) == "homeassistant/switch/tv/party_qr/config"
    assert p["command_topic"] == "sendspin_frame/tv/party_qr/set"
    assert (p["payload_on"], p["payload_off"]) == ("ON", "OFF")
    assert e.restorable and e.parse("ON") is True and e.state_payload() == "OFF"


def test_party_from_answers():
    from sendspin_frame.ma_api import PARTY_NO_GUESTS, party_from

    assert party_from(None, None) == PARTY_NO_GUESTS  # guest access off
    # Name and text left blank in the plugin: still a title and caption, like the WiFi card.
    default = QrCard(URL, "Party", "Scan to add songs to the queue")
    assert party_from(URL, {"party_name": "  ", "qr_text": ""}) == default
    assert party_from(URL, None) == default  # no config
    assert party_from(URL, {"party_name": "Birthday party",
                            "qr_text": "Scan to add your songs to the queue"}) == QrCard(
        URL, "Party: Birthday party", "Scan to add your songs to the queue")


class _FakeApi:
    """MusicAssistantApi with canned command answers instead of a websocket."""

    def __new__(cls, answers):
        from sendspin_frame.ma_api import MusicAssistantApi

        class Api(MusicAssistantApi):
            async def _command(self, command, **args):
                self.asked.append(command)
                answer = answers[command]
                if isinstance(answer, Exception):
                    raise answer
                return answer

        reported = []
        api = Api("ws://x/ws", "token", lambda: None, lambda m: None, reported.append)
        api.asked, api.reported = [], reported
        return api


@pytest.mark.parametrize(("answers", "expected"), [
    ({"party/url": URL, "party/config": {"party_name": "Birthday party",
                                         "qr_text": "Scan to add your songs to the queue"}},
     QrCard(URL, "Party: Birthday party", "Scan to add your songs to the queue")),
    ({"party/url": None}, "PARTY_NO_GUESTS"),
    ({"party/url": "CommandError:12"}, "PARTY_NO_PLUGIN"),
    ({"party/url": "CommandError:22"}, "PARTY_NO_PERMISSION"),
])
def test_fetch_party(answers, expected):
    from sendspin_frame import ma_api

    answers = {k: ma_api.CommandError("nope", int(v.split(":")[1]))
               if isinstance(v, str) and v.startswith("CommandError") else v
               for k, v in answers.items()}
    expected = getattr(ma_api, expected) if isinstance(expected, str) else expected
    api = _FakeApi(answers)
    assert asyncio.run(api._fetch_party()) == expected


def test_party_follows_the_switch_and_refreshes():
    from sendspin_frame import ma_api

    api = _FakeApi({"party/url": URL, "party/config": {}})

    async def go():
        api.set_party(True)  # not connected yet: say so
        assert api.reported == [ma_api.PARTY_WAITING]
        task = asyncio.create_task(api._keep_party())
        await asyncio.sleep(0.05)
        assert api.reported[-1] == QrCard(URL, "Party", "Scan to add songs to the queue")
        assert api.asked == ["party/url", "party/config"]
        # Music Assistant's settings changed (e.g. guest access off): asked again at once.
        api._on_event({"event": "providers_updated"})
        await asyncio.sleep(0.05)
        assert api.asked.count("party/url") == 2
        assert len(api.reported) == 2  # same link: nothing new to draw
        api.set_party(False)
        assert api.reported[-1] is None
        await asyncio.sleep(0.05)
        assert api.asked.count("party/url") == 2  # off: no more asking
        task.cancel()

    asyncio.run(go())


def test_command_errors_keep_their_code():
    from sendspin_frame.ma_api import CommandError

    api = _FakeApi({})
    fut_loop = asyncio.new_event_loop()
    try:
        fut = fut_loop.create_future()
        api._pending["7"] = fut

        class Msg:
            type = aiohttp.WSMsgType.TEXT

            @staticmethod
            def json():
                return {"message_id": 7, "error_code": 12, "details": "Invalid command"}

        class Ws:
            def __aiter__(self):
                async def gen():
                    yield Msg()
                return gen()

        with pytest.raises(ConnectionError):
            fut_loop.run_until_complete(api._read(Ws()))
        assert isinstance(fut.exception(), CommandError) and fut.exception().code == 12
    finally:
        fut_loop.close()
