"""The WiFi QR code: logs guests' phones in to a WiFi network, stacked with the Party code."""

from __future__ import annotations

import json
import time

import pytest
from PIL import Image

from sendspin_frame.config import FrameConfig, WifiConfig, load_config
from sendspin_frame.renderer import QR_DARK, Renderer, qr_modules
from sendspin_frame.state import Photo, QrCard, SharedState, Track
from sendspin_frame.wifi_qr import wifi_card, wifi_payload

PARTY = QrCard("https://app.music-assistant.io/?remote_id=ABCDEFGHIJKLMNOP&join=AbCdEf12",
               "Birthday party", "Scan to add your songs to the queue")
WIFI = wifi_card(WifiConfig(show_qr=True, ssid="Guests", password="correct horse"))
SIZES = [(320, 240), (800, 480), (1920, 1080), (1080, 1920)]


def _overlap(a, b) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def test_payload():
    assert wifi_payload("Guests", "correct horse") == "WIFI:T:WPA;S:Guests;P:correct horse;;"
    assert wifi_payload("Cafe", security="nopass") == "WIFI:T:nopass;S:Cafe;;"
    assert wifi_payload("Old", "12345", "WEP", hidden=True) == "WIFI:T:WEP;S:Old;P:12345;H:true;;"
    # ; , : " and \ have a meaning in the format: escaped with a backslash.
    assert (wifi_payload('a;b,c:d"e\\f', 'p;w') ==
            'WIFI:T:WPA;S:a\\;b\\,c\\:d\\"e\\\\f;P:p\\;w;;')


def test_card():
    assert WIFI == QrCard("WIFI:T:WPA;S:Guests;P:correct horse;;", "WiFi: Guests",
                          "Password: correct horse")
    hidden = wifi_card(WifiConfig(ssid="Guests", password="x", show_password=False))
    assert hidden.text == "Scan to join the WiFi" and "x" not in hidden.text
    assert wifi_card(WifiConfig(ssid="Cafe", security="nopass")).data == "WIFI:T:nopass;S:Cafe;;"
    # Not set up: a card without a code that says what's missing.
    for cfg, missing in ((WifiConfig(), "wifi.ssid"), (WifiConfig(ssid="Guests"), "wifi.password")):
        card = wifi_card(cfg)
        assert card.data is None and missing in card.text


def test_config(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[wifi]\nshow_qr = true\nssid = "Guests"\npassword = "pw"\n')
    cfg = load_config(str(path))
    assert cfg.wifi.show_qr and cfg.wifi.ssid == "Guests" and cfg.wifi.security == "WPA"
    path.write_text('[wifi]\nsecurity = "WPA2"\n')
    with pytest.raises(ValueError, match="wifi.security"):
        load_config(str(path))


@pytest.mark.parametrize("size", SIZES)
def test_two_cards_stack_in_the_room_of_one(size):
    W, H = size
    r = Renderer(FrameConfig(), size)
    # The biggest card on its own: a code, a title and two lines of text.
    biggest = QrCard(PARTY.data, PARTY.title, "Scan this code to add your favourite songs to "
                     "the queue of the party, then dance")
    assert len(r._card_layout(biggest, r._qr_base_side())[4]) == 2
    alone = r.qr_box((biggest,))
    side_alone = r._qr_column((biggest,))[0]
    for cards in ((WIFI, PARTY), (wifi_card(WifiConfig()), PARTY),
                  (wifi_card(WifiConfig()), QrCard(None, "Party QR code", "Waiting…"))):
        side, (top, bottom) = r._qr_column(cards)
        assert top[3] < bottom[1]  # WiFi above Party, apart
        box = r.qr_box(cards)
        x0, y0, x1, y1 = box
        assert 0 <= x0 and x1 <= W and 0 <= y0 and y1 <= H
        assert abs((y0 + y1) - H) <= 1 and x1 == alone[2]  # centred, right-aligned as before
        assert side <= side_alone
        if H >= 400:  # tiny screens: the fonts are at their minimum, two cards need more room
            assert y1 - y0 <= alone[3] - alone[1] + 2  # no bigger than one card
        assert not _overlap(box, r.badge_box()) and not _overlap(box, r.popup_box())
        assert not _overlap(box, r.corner_box())


def test_both_codes_scan():
    """Both codes drawn in full, with whole pixels per module, big enough for a 1080p TV."""
    r = Renderer(FrameConfig(), (1920, 1080))
    base = Image.new("RGB", r.size, (40, 40, 40))
    cards = (QrCard(WIFI.data), QrCard(PARTY.data))  # no text: everything dark is the code
    r.draw_qr_cards(base, cards)
    side, boxes = r._qr_column(cards)
    for card, (bx0, by0, bx1, by1) in zip(cards, boxes, strict=True):
        pad = r._card_layout(card, side)[0]
        crop = base.crop((bx0 + pad, by0 + pad, bx1 - pad, by1 - pad)).convert("L")
        x0, y0, x1, y1 = crop.point(lambda v: 255 if v < 128 else 0).getbbox()
        modules = qr_modules(card.data)
        n = modules.width
        scale = (x1 - x0) / n
        assert scale == int(scale) and (y1 - y0) == n * scale and scale >= 5
        for my in range(n):
            for mx in range(n):
                px = crop.getpixel((int(x0 + (mx + 0.5) * scale), int(y0 + (my + 0.5) * scale)))
                assert (px < 128) == (modules.getpixel((mx, my)) == 0)


@pytest.mark.parametrize("size", SIZES)
def test_layouts_with_both_codes(size):
    r = Renderer(FrameConfig(), size)
    cards = (WIFI, PARTY)
    box = r.qr_box(cards)
    now = time.monotonic()
    track = Track(title="A Really Quite Long Song Title That Needs To Wrap (Live)",
                  artist="Artist", album="Album", progress_ms=1000, duration_ms=200_000,
                  anchor_mono=now)
    np = r.now_playing(track, None, 0, lambda: False, None, True, cards)
    assert not _overlap(np.dyn_box, box)
    assert np.key != r.now_playing(track, None, 0, lambda: False, None, True, (PARTY,)).key
    clock = r.clock(True, "MA", cards)
    assert clock.dyn_box[2] <= box[0]
    photo = r.photo(Photo(Image.new("RGB", size, (90, 90, 90)), serial=1), True, cards)
    for scene in (np, clock, photo):
        frame = scene.frame(now)
        for card_box in r._qr_column(cards)[1]:
            assert QR_DARK in {c for _, c in frame.crop(card_box).getcolors(1 << 20)}


def test_state_and_engine():
    from sendspin_frame.display import Display
    from sendspin_frame.engine import Engine

    class Capture(Display):
        width, height = 640, 360

        def __init__(self):
            pass

        def show(self, img, box=None, fast=False):
            pass

    cfg = FrameConfig()
    cfg.display.transition_ms = 0
    cfg.idle.mode = "blank"
    state = SharedState()
    engine = Engine(cfg, state, Capture())
    now = time.monotonic()
    assert engine._mode(state.snapshot(), now) == "off"
    state.set_wifi(WIFI)  # keeps the screen on, like the Party code
    assert engine._mode(state.snapshot(), now) == "clock"
    state.set_party(PARTY)
    assert state.snapshot().qr_cards == (WIFI, PARTY)  # WiFi on top
    assert engine._scene_key("clock", state.snapshot())[-1] == (WIFI, PARTY)
    state.set_wifi(None)
    assert state.snapshot().qr_cards == (PARTY,)


def test_wifi_entities():
    from sendspin_frame.config import MqttConfig
    from sendspin_frame.mqtt import MqttBridge, make_wifi_entities

    got = {}
    sw, ssid, pw = make_wifi_entities(lambda: False, lambda v: got.update(show=v),
                                      lambda: "Guests", lambda v: got.update(ssid=v),
                                      lambda: "pw", lambda v: got.update(pw=v))
    b = MqttBridge(MqttConfig(host="x"), "TV", [sw, ssid, pw])
    p = json.loads(b.discovery_payload(sw))
    assert b.discovery_topic(sw) == "homeassistant/switch/tv/wifi_qr/config"
    assert p["command_topic"] == "sendspin_frame/tv/wifi_qr/set"
    assert p["name"] == "WiFi QR code on screen"
    assert sw.restorable and sw.parse("ON") is True and sw.state_payload() == "OFF"
    p = json.loads(b.discovery_payload(ssid))
    assert b.discovery_topic(ssid) == "homeassistant/text/tv/wifi_ssid/config"
    assert p["entity_category"] == "config" and p["max"] == 32 and "mode" not in p
    assert ssid.restorable and ssid.parse(" Guests\n") == "Guests"
    p = json.loads(b.discovery_payload(pw))
    assert b.discovery_topic(pw) == "homeassistant/text/tv/wifi_password/config"
    assert p["mode"] == "password" and p["max"] == 63 and p["entity_category"] == "config"
    # A password is kept exactly as typed (spaces too).
    assert pw.restorable and pw.secret and pw.parse(" sp ace ") == " sp ace "
    assert pw.state_payload() == "pw"


def test_restore_keeps_the_password_out_of_the_log(caplog):
    """The retained state comes back from the broker at start-up; only the name is logged."""
    import asyncio
    import logging

    from sendspin_frame.config import MqttConfig
    from sendspin_frame.mqtt import MqttBridge, make_wifi_entities

    values = {"show": False, "ssid": "", "pw": ""}
    ents = make_wifi_entities(lambda: values["show"], lambda v: values.update(show=v),
                              lambda: values["ssid"], lambda v: values.update(ssid=v),
                              lambda: values["pw"], lambda v: values.update(pw=v))
    b = MqttBridge(MqttConfig(host="x"), "TV", ents)
    retained = {"wifi_qr": "ON", "wifi_ssid": "Guests", "wifi_password": "s3cret pass"}

    class Msg:
        def __init__(self, topic, payload):
            self.payload = payload.encode()
            self.topic = type("T", (), {"matches": lambda _, t: t == topic})()

    class Client:
        def __init__(self):
            self.messages = self._messages()

        async def _messages(self):
            for e in ents:
                yield Msg(b.state_topic(e), retained[e.key])

        async def subscribe(self, *a, **k):
            pass

        async def unsubscribe(self, *a, **k):
            pass

    with caplog.at_level(logging.INFO, logger="sendspin_frame.mqtt"):
        asyncio.run(b._restore(Client()))
    assert values == {"show": True, "ssid": "Guests", "pw": "s3cret pass"}
    assert "Guests" in caplog.text and "s3cret" not in caplog.text
