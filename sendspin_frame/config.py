"""Configuration for the display side of sendspin-frame (TOML file)."""

from __future__ import annotations

import logging
import tomllib
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

MUSIC_SCREENS = ("cover", "photos")


@dataclass
class SendspinConfig:
    # Player name shown in Music Assistant (empty = the hostname).
    name: str = ""
    # Audio output, see `sendspin audio-devices list` (empty = system default).
    audio_device: str = ""
    # Audio delay in ms until Music Assistant connects; Music Assistant then sends its own
    # per-player delay setting, which replaces this value.
    delay_ms: int = 0
    # Connect to Music Assistant at this address instead of waiting to be discovered (mDNS),
    # e.g. "ws://192.168.1.10:8927/sendspin". Reconnects on its own. Empty = discovery.
    server_url: str = ""
    # Extra `sendspin daemon` command line options, e.g. ["--url", "ws://192.168.1.10:8927/sendspin"].
    extra_args: list[str] = field(default_factory=list)
    # The most audio (kB, as sent: FLAC or PCM) Music Assistant may send ahead of playback.
    # sendspin itself says 32 MB, so at every track start Music Assistant pushes ~30 s of
    # audio as fast as the network goes, which floods a Pi Zero's WiFi for 10-25 s (late
    # pause, sync errors). 1536 kB is ~6-9 s of audio. 0 = sendspin's own 32 MB.
    buffer_kb: int = 1536


@dataclass
class DisplayConfig:
    # "/dev/fb0" for the real screen, "png:/path/file.png" to render into a PNG (testing).
    device: str = "/dev/fb0"
    # Output size override; 0 = use the framebuffer's size (PNG backend defaults to 1280x720).
    width: int = 0
    height: int = 0
    # Software rotation of the whole picture: 0, 90, 180 or 270.
    rotate: int = 0
    # Crossfade length between screens / photos (0 disables animations).
    transition_ms: int = 700
    transition_fps: int = 25
    # Turn the screen off in this window, e.g. "23:00-07:00" (empty = never).
    # The screen always wakes up when music starts playing.
    sleep: str = ""
    # OLED burn-in protection: move the whole picture up to this many pixels (0 = off),
    # to a new position every `pixel_shift_minutes`.
    pixel_shift: int = 0
    pixel_shift_minutes: float = 3
    # CPU use, RAM use and CPU temperature in the top-left corner (also switchable over MQTT).
    show_stats: bool = False
    # Put the console into graphics mode so the text cursor / login prompt never shows.
    hide_console: bool = True
    console_tty: str = "/dev/tty1"


@dataclass
class NowPlayingConfig:
    # What to show while music plays: "cover" (album art, title, progress) or "photos"
    # (keep the Photo Frames slideshow going; falls back to "cover" while there's no photo).
    screen: str = "cover"
    # When playback is paused, keep showing the track for this long, then go idle.
    paused_timeout: int = 90
    # When playback stops, go idle after this many seconds.
    stopped_timeout: int = 5
    show_album: bool = True
    show_progress: bool = True
    # Requested artwork size in pixels (0 = derive from the screen size).
    artwork_size: int = 0


@dataclass
class PhotosConfig:
    # Public Photo Frames URL: https://cloud.example.com/apps/photo_frames/<token>
    url: str = ""
    # "contain" shows the whole photo on a blurred fill, "cover" fills the screen (crops).
    fit: str = "contain"
    show_clock: bool = True
    show_date: bool = True
    # Show when / where the photo was taken (from the Photo Frames headers).
    show_info: bool = True
    # Small Music Assistant logo in the top-right corner of the photo and cover screens:
    # green = connected, red = not.
    show_status: bool = True
    # While music plays over the photos: icon (music / radio / podcast / audiobook), title,
    # artist and album / station / show in a small popup next to that logo (long text scrolls).
    show_now_playing: bool = True
    # Never poll faster than this, even if the frame rotates every minute.
    min_refresh: int = 20
    # Verify TLS certificates (set false for self-signed Nextcloud certs).
    verify_tls: bool = True
    # Download photos at most this fast (kB/s), so a download never crowds out the audio
    # stream on the WiFi. 0 = no limit.
    download_kbps: int = 150


@dataclass
class IdleConfig:
    # What to show when nothing is playing: "photos", "clock" or "blank" (screen off).
    # "photos" falls back to "clock" while no photo is available.
    mode: str = "photos"


@dataclass
class MqttConfig:
    # MQTT broker for Home Assistant (empty host = MQTT off).
    host: str = ""
    port: int = 1883
    username: str = ""
    password: str = ""
    # Home Assistant's MQTT discovery prefix.
    discovery_prefix: str = "homeassistant"
    # Seconds between updates of the diagnostic sensors (CPU temperature, CPU use, RAM, uptime,
    # IP address, WiFi signal, ...). 0 = no diagnostic sensors.
    stats_interval: float = 30


@dataclass
class UpdatesConfig:
    # Check for updates (Raspberry Pi OS packages, the Python packages in the venv and new
    # versions of sendspin-frame) and show the counts plus "Update" buttons in Home Assistant.
    # The buttons run through a root helper installed by install.sh.
    # Without [mqtt] only the popup on the screen is left (see show_on_screen).
    enabled: bool = True
    # Updates in the top-left corner of the screen: a line while a newer sendspin-frame is
    # available (with the system stats on: every available update), plus the live view below.
    show_on_screen: bool = True
    # While an update runs (buttons in Home Assistant), show its output as it comes, under the
    # system stats. Needs show_on_screen.
    show_progress: bool = True
    # Hours between checks (0 = only when the "Check for updates" button is pressed).
    check_hours: float = 6
    # The root helper (installed by install.sh, allowed through /etc/sudoers.d/sendspin-frame).
    helper: str = "/usr/local/sbin/sendspin-frame-update"


@dataclass
class MusicAssistantConfig:
    # Music Assistant's own API, to know whether it's music, radio, a podcast or an audiobook,
    # and the station / podcast / book name (Sendspin doesn't send these). Needs a long-lived
    # token: in Music Assistant, click your user > Profile > Long-lived access tokens > Create.
    # Empty = off (a track without a length is then shown as radio).
    token: str = ""
    # e.g. "http://192.168.1.10:8095" (empty = the host of sendspin.server_url, port 8095).
    url: str = ""


@dataclass
class PartyConfig:
    # The guest QR code of Music Assistant's Party plugin in the centre-right of the screen, so
    # guests can scan it and add songs to the queue. Also switchable from Home Assistant
    # ("Party QR code on screen"). Needs [music_assistant] (token) and, in Music Assistant, the
    # Party plugin with "Enable Guest Access via QR Code" on.
    show_qr: bool = False


WIFI_SECURITY = ("WPA", "WEP", "nopass")


@dataclass
class WifiConfig:
    # A QR code that logs guests' phones in to a WiFi network: point the camera at it, tap
    # "Join". In the centre-right of the screen, above the Party QR code when both are on.
    # Also switchable from Home Assistant ("WiFi QR code on screen").
    show_qr: bool = False
    ssid: str = ""  # the network's name
    password: str = ""
    # "WPA" (WPA, WPA2 and WPA3 Personal), "WEP" or "nopass" (an open network).
    security: str = "WPA"
    hidden: bool = False  # the network doesn't broadcast its name
    # Show the password as text under the code, for guests who can't scan it.
    show_password: bool = True


@dataclass
class StyleConfig:
    # Optional font overrides (paths to .ttf/.otf files).
    font_regular: str = ""
    font_bold: str = ""
    # 24h clock ("%H:%M") or e.g. "%I:%M" for 12h.
    clock_format: str = "%H:%M"
    date_format: str = "%A %-d %B"
    # Background darkening for the blurred artwork, 0 (black) .. 1 (unchanged).
    background_brightness: float = 0.42


@dataclass
class FrameConfig:
    sendspin: SendspinConfig = field(default_factory=SendspinConfig)
    display: DisplayConfig = field(default_factory=DisplayConfig)
    now_playing: NowPlayingConfig = field(default_factory=NowPlayingConfig)
    photos: PhotosConfig = field(default_factory=PhotosConfig)
    idle: IdleConfig = field(default_factory=IdleConfig)
    mqtt: MqttConfig = field(default_factory=MqttConfig)
    updates: UpdatesConfig = field(default_factory=UpdatesConfig)
    music_assistant: MusicAssistantConfig = field(default_factory=MusicAssistantConfig)
    party: PartyConfig = field(default_factory=PartyConfig)
    wifi: WifiConfig = field(default_factory=WifiConfig)
    style: StyleConfig = field(default_factory=StyleConfig)


def _apply(obj: Any, data: dict[str, Any], prefix: str) -> None:
    known = {f.name: f for f in fields(obj)}
    for key, value in data.items():
        if key not in known:
            logger.warning("Unknown config key %s%s (ignored)", prefix, key)
            continue
        current = getattr(obj, key)
        if is_dataclass(current):
            if not isinstance(value, dict):
                raise ValueError(f"[{prefix}{key}] must be a table")
            _apply(current, value, f"{prefix}{key}.")
            continue
        if isinstance(current, bool) and not isinstance(value, bool):
            raise ValueError(f"{prefix}{key} must be true or false")
        if isinstance(current, (int, float)) and not isinstance(current, bool):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{prefix}{key} must be a number")
            value = type(current)(value)
        if isinstance(current, list) and not (
            isinstance(value, list) and all(isinstance(v, str) for v in value)
        ):
            raise ValueError(f"{prefix}{key} must be a list of strings")
        if isinstance(current, str) and not isinstance(value, str):
            raise ValueError(f"{prefix}{key} must be a string")
        setattr(obj, key, value)


def load_config(path: str | None) -> FrameConfig:
    """Load the TOML config; a missing file just gives defaults."""
    cfg = FrameConfig()
    if not path:
        return cfg
    p = Path(path)
    if not p.exists():
        logger.warning("Config file %s not found, using defaults", p)
        return cfg
    with p.open("rb") as fh:
        _apply(cfg, tomllib.load(fh), "")
    if cfg.display.rotate not in (0, 90, 180, 270):
        raise ValueError("display.rotate must be 0, 90, 180 or 270")
    if not 0 <= cfg.display.pixel_shift <= 50:
        raise ValueError("display.pixel_shift must be between 0 and 50 pixels")
    if cfg.display.pixel_shift_minutes <= 0:
        raise ValueError("display.pixel_shift_minutes must be more than 0")
    if cfg.photos.fit not in ("contain", "cover"):
        raise ValueError('photos.fit must be "contain" or "cover"')
    if cfg.now_playing.screen not in MUSIC_SCREENS:
        raise ValueError('now_playing.screen must be "cover" or "photos"')
    if cfg.idle.mode not in ("photos", "clock", "blank"):
        raise ValueError('idle.mode must be "photos", "clock" or "blank"')
    if cfg.sendspin.buffer_kb < 0:
        raise ValueError("sendspin.buffer_kb must be 0 or more")
    if cfg.photos.download_kbps < 0:
        raise ValueError("photos.download_kbps must be 0 or more")
    if cfg.updates.check_hours < 0:
        raise ValueError("updates.check_hours must be 0 or more")
    if cfg.wifi.security not in WIFI_SECURITY:
        raise ValueError('wifi.security must be "WPA", "WEP" or "nopass"')
    return cfg
