"""Thread-safe shared state between the asyncio side (Sendspin, Nextcloud) and the render thread."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, replace

from PIL import Image


@dataclass(frozen=True)
class Track:
    title: str | None = None
    artist: str | None = None
    album: str | None = None
    album_artist: str | None = None
    artwork_url: str | None = None
    year: int | None = None
    # Progress as reported by the server, anchored at `anchor_mono` (time.monotonic()).
    progress_ms: int | None = None
    duration_ms: int | None = None
    speed: int = 1000  # playback speed * 1000 (0 = paused)
    anchor_mono: float = 0.0

    def position_ms(self, now_mono: float) -> int | None:
        if self.progress_ms is None:
            return None
        pos = self.progress_ms + (now_mono - self.anchor_mono) * self.speed
        if self.duration_ms:
            pos = min(pos, self.duration_ms)
        return max(0, int(pos))

    def content_key(self) -> tuple:
        return (self.title, self.artist, self.album, self.album_artist)


MEDIA_KINDS = ("music", "radio", "podcast", "audiobook")


@dataclass(frozen=True)
class MediaInfo:
    """What Music Assistant says this player is playing (Sendspin itself doesn't tell)."""

    kind: str = "music"  # one of MEDIA_KINDS
    source: str | None = None  # radio station, podcast / audiobook name, or album


@dataclass(frozen=True)
class QrCard:
    """A QR code on a card in the centre-right of the screen: the guest link of Music
    Assistant's Party plugin, or the login of a WiFi network."""

    data: str | None  # what the code holds; None = no code to show (`text` says why)
    title: str | None = None  # above the code (the party's name, the WiFi network)
    text: str | None = None  # caption under the code, or why there is no code


@dataclass(frozen=True)
class Photo:
    image: Image.Image
    taken_at: float | None = None  # unix timestamp
    place: str | None = None
    serial: int = 0


@dataclass(frozen=True)
class Snapshot:
    connected: bool
    server_name: str | None
    playback: str  # "playing" | "paused" | "stopped"
    playback_since: float  # monotonic time of the last playback state change
    track: Track | None
    artwork: Image.Image | None
    artwork_serial: int
    photo: Photo | None
    music_screen: str  # "cover" | "photos": what to show while music plays
    show_stats: bool  # CPU / RAM / temperature overlay
    # Top-left corner, see UpdateManager.screen_notice / screen_summary / screen_console.
    update_notice: str | None  # without the stats: only sendspin-frame's updates
    update_summary: str | None  # with the stats: every available update
    update_console: tuple[str, str, tuple[str, ...]] | None  # running update: state, title, lines
    pairing_code: str | None  # shown full screen while Music Assistant pairs with us
    pairing_since: float
    media: MediaInfo | None  # from the Music Assistant API, None = not known
    party: QrCard | None  # the Party QR code on screen, None = off
    wifi: QrCard | None  # the WiFi QR code on screen, None = off
    version: int

    @property
    def qr_cards(self) -> tuple[QrCard, ...]:
        """The QR codes on screen, top to bottom: WiFi first (guests join it first)."""
        return tuple(c for c in (self.wifi, self.party) if c is not None)


class SharedState:
    """Holds the latest known state; the render thread waits on `changed`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.changed = threading.Event()
        self._snap = Snapshot(
            connected=False, server_name=None, playback="stopped",
            playback_since=time.monotonic(), track=None, artwork=None,
            artwork_serial=0, photo=None, music_screen="cover", show_stats=False,
            update_notice=None, update_summary=None, update_console=None,
            pairing_code=None, pairing_since=0.0, media=None, party=None, wifi=None,
            version=0,
        )
        # Latest Sendspin sync numbers (syncstats.SyncStats) for the stats overlay. Kept out of
        # the snapshot on purpose: they change every few seconds and must not trigger redraws.
        self.sync = None

    def snapshot(self) -> Snapshot:
        with self._lock:
            return self._snap

    def _update(self, **changes) -> None:
        with self._lock:
            if "playback" in changes and changes["playback"] != self._snap.playback:
                changes["playback_since"] = time.monotonic()
            self._snap = replace(self._snap, version=self._snap.version + 1, **changes)
        self.changed.set()

    def set_connection(self, connected: bool, server_name: str | None = None) -> None:
        if connected:
            self._update(connected=True, server_name=server_name)
        else:
            self._update(connected=False, server_name=None, playback="stopped")

    def set_playback(self, playback: str) -> None:
        self._update(playback=playback)

    def set_track(self, track: Track | None) -> None:
        self._update(track=track)

    def set_artwork(self, image: Image.Image | None) -> None:
        with self._lock:
            serial = self._snap.artwork_serial + 1
        self._update(artwork=image, artwork_serial=serial)

    def set_photo(self, photo: Photo | None) -> None:
        self._update(photo=photo)

    def set_music_screen(self, screen: str) -> None:
        self._update(music_screen=screen)

    def set_show_stats(self, show: bool) -> None:
        self._update(show_stats=show)

    def set_updates(self, notice: str | None, summary: str | None = None,
                    console: tuple[str, str, tuple[str, ...]] | None = None) -> None:
        self._update(update_notice=notice, update_summary=summary, update_console=console)

    def set_media(self, media: MediaInfo | None) -> None:
        self._update(media=media)

    def set_party(self, party: QrCard | None) -> None:
        if party != self._snap.party:
            self._update(party=party)

    def set_wifi(self, wifi: QrCard | None) -> None:
        if wifi != self._snap.wifi:
            self._update(wifi=wifi)

    def set_pairing_code(self, code: str | None) -> None:
        self._update(pairing_code=code, pairing_since=time.monotonic())
