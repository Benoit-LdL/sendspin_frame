"""The official `sendspin daemon`, extended with the metadata + artwork roles and a screen.

Audio playback, clock sync, volume, reconnects and settings are 100% the upstream sendspin
daemon. We only (1) ask the server for metadata and album artwork as well, and (2) forward
what arrives to the screen process (see screen.py), so drawing never competes with the audio.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
from pathlib import Path

import aiohttp
from aiosendspin.client import SendspinClient
from aiosendspin.models.artwork import ArtworkChannel
from aiosendspin.models.core import GroupUpdateServerPayload, ServerStatePayload
from aiosendspin.models.metadata import SessionUpdateMetadata
from aiosendspin.models.types import ArtworkSource, PictureFormat, Roles
from sendspin.daemon import daemon as daemon_mod

from . import netlimit
from .config import FrameConfig
from .photoframe import PhotoFrameFetcher
from .screen import ScreenProcess
from .state import Track
from .syncstats import tracker as sync_tracker

logger = logging.getLogger(__name__)

ARTWORK_URL_FALLBACK_S = 3.0
# After a stream starts, the player fills its buffer as fast as the network allows: no photo
# downloads during that time (see PhotoFrameFetcher.hold).
PHOTO_HOLD_AFTER_STREAM_S = 15.0
# Cover art fetched from an artwork URL: the same rate limit as photos, at least this.
ARTWORK_MIN_KBPS = 300
# The sendspin release sendspin-frame was last tested with (it's not pinned, see pyproject).
TESTED_SENDSPIN = "9.1.0"
# What FrameDaemon overrides or uses in the upstream daemon.
SENDSPIN_HOOKS = ("_create_client", "_attach_client", "_show_pairing_code")
SYNC_STATS_INTERVAL_S = 2.0
# Forget a pairing code that was never cleared (pairing abandoned), as the screen does.
PAIRING_TIMEOUT_S = 300
# Update lines / live view on the screen: at most this often (a running update can print a lot).
UPDATES_PUSH_S = 0.3
RUN_RECORD = "sendspin-frame-run.json"
# The audio buffer chosen in Home Assistant: saved, and used from the next start on.
BUFFER_FILE = "sendspin-frame-buffer-kb"


def install_id() -> str:
    """The installed commit (install.sh records it), else the package version."""
    from .update_helper import UPDATE_CONF, parse_update_conf

    try:
        commit = parse_update_conf(UPDATE_CONF.read_text()).get("COMMIT")
    except OSError:
        commit = None
    if commit:
        return commit
    from .mqtt import _sw_version

    return _sw_version()


class FrameRuntime:
    """Listens to the Sendspin client and forwards everything to the screen process."""

    def __init__(self, cfg: FrameConfig) -> None:
        self.cfg = cfg
        self.screen = ScreenProcess(cfg)
        self._tasks: list[asyncio.Task] = []
        self._client: SendspinClient | None = None
        self._group_playback: str | None = None
        # Mirror of what the screen knows, to avoid sending redundant updates.
        self._connected = False
        self._server_name: str | None = None
        self._playback = "stopped"
        self._music_screen = cfg.now_playing.screen
        self._show_stats = cfg.display.show_stats
        self._updates = None  # updates.UpdateManager
        self._updates_sent: tuple | None = None  # what the screen shows
        self._updates_push: asyncio.TimerHandle | None = None
        self._photos_url = cfg.photos.url
        self._photo_task: asyncio.Task | None = None
        self._art_received_at = 0.0
        self._art_url: str | None = None
        self._art_url_task: asyncio.Task | None = None
        self.sendspin_id: str | None = None  # our player id on the Sendspin side
        self.audio_handler = None  # upstream AudioStreamHandler, for the sync stats
        self._stream_started_at = 0.0  # monotonic
        # sendspin.buffer_kb, or what Home Assistant set (see set_buffer_kb).
        self.buffer_kb = cfg.sendspin.buffer_kb
        # The size that went to Music Assistant when the player connected (None = not yet): a
        # change only takes effect at the next start.
        self.buffer_in_use_kb: int | None = None
        self.state_dir: Path | None = None  # the sendspin settings directory (set by the daemon)
        self._bridge = None  # mqtt.MqttBridge, with [mqtt]
        # What Home Assistant's media sensors show ("" = nothing, pairing code None = none).
        self._media: dict[str, str | None] = {
            "track_title": "", "artist": "", "album": "", "pairing_code": None}
        self._pairing_clear: asyncio.Task | None = None
        self._run = None  # sysstats.RunRecord
        self._party_qr = cfg.party.show_qr  # the Party QR code on screen
        self._wifi_qr = cfg.wifi.show_qr  # the WiFi QR code on screen
        # The network of the WiFi QR code: [wifi], or what Home Assistant set.
        self._wifi = dataclasses.replace(cfg.wifi)
        self._ma_api = None  # ma_api.MusicAssistantApi, with [music_assistant] token

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        reset_reason = None
        if self.state_dir is not None:
            from .sysstats import RunRecord

            self._run = RunRecord(self.state_dir / RUN_RECORD, install_id())
            self._load_buffer_kb()
            reset_reason = self._run.start()
            logger.info("Started: %s", reset_reason)
        await asyncio.to_thread(self.screen.start)
        self._start_photos()
        if self.screen.running:
            self._tasks.append(asyncio.create_task(self._sync_stats_loop(), name="sync-stats"))
        ma = self.cfg.music_assistant
        if self.screen.running and ma.token:
            from .ma_api import MusicAssistantApi, api_url

            url = api_url(ma.url, self.cfg.sendspin.server_url)
            if url:
                api = MusicAssistantApi(url, ma.token, lambda: self.sendspin_id,
                                        lambda media: self.screen.send("media", media),
                                        lambda party: self.screen.send("party", party))
                self._ma_api = api
                self._tasks.append(asyncio.create_task(api.run(), name="music-assistant-api"))
            else:
                logger.warning("music_assistant.token is set but there is no address: "
                               "set music_assistant.url (or sendspin.server_url)")
        self.set_party_qr(self._party_qr)
        self.set_wifi_qr(self._wifi_qr)
        updates = None
        notice_on_screen = self.cfg.updates.show_on_screen and self.screen.running
        if self.cfg.updates.enabled and (self.cfg.mqtt.host or notice_on_screen):
            from .updates import UpdateManager

            # The helper needs root: install.sh adds the sudoers rule for it. Low priority,
            # so apt never competes with the audio.
            updates = UpdateManager(self.cfg.updates,
                                    ["nice", "-n", "10", "sudo", "-n", self.cfg.updates.helper])
            if notice_on_screen:
                self._updates = updates
                updates.on_change = self._push_updates
                if self.cfg.updates.show_progress:
                    updates.on_output = self._push_updates
            self._tasks.append(asyncio.create_task(updates.run(), name="updates"))
        if self.cfg.mqtt.host:
            from .mqtt import (
                MqttBridge,
                make_buffer_entity,
                make_entities,
                make_media_entities,
                make_party_entity,
                make_restart_entity,
                make_stats_entities,
                make_update_entities,
                make_wifi_entities,
            )

            entities = make_entities(lambda: self._music_screen, self.set_music_screen,
                                     lambda: self._show_stats, self.set_show_stats,
                                     lambda: self._photos_url, self.set_photos_url)
            entities.append(make_party_entity(lambda: self._party_qr, self.set_party_qr))
            entities += make_wifi_entities(lambda: self._wifi_qr, self.set_wifi_qr,
                                           lambda: self._wifi.ssid, self.set_wifi_ssid,
                                           lambda: self._wifi.password, self.set_wifi_password)
            entities += make_media_entities(self._media.get)
            entities.append(make_restart_entity(self._request_restart))
            entities.append(make_buffer_entity(lambda: self.buffer_kb, self.set_buffer_kb,
                                               lambda: self.buffer_in_use_kb))
            stats: dict[str, object] = {"reset_reason": reset_reason}
            stats_keys: list[str] = []
            if self.cfg.mqtt.stats_interval > 0:
                stats_entities = make_stats_entities(stats.get)
                stats_keys = [e.key for e in stats_entities]
                entities += stats_entities
            if updates is not None:
                entities += make_update_entities(updates)
            bridge = MqttBridge(self.cfg.mqtt, self.cfg.sendspin.name, entities)
            self._bridge = bridge
            if updates is not None:
                to_screen = updates.on_change

                def on_change() -> None:
                    bridge.notify()
                    to_screen()

                updates.on_change = on_change
            if stats_keys:
                self._tasks.append(asyncio.create_task(
                    self._publish_stats(bridge, stats, stats_keys), name="mqtt-stats"))
            self._tasks.append(asyncio.create_task(bridge.run(), name="mqtt"))

    async def _publish_stats(self, bridge, stats: dict[str, object], keys: list[str]) -> None:
        """Refresh the diagnostic sensors in Home Assistant (a few small /proc and /sys reads)."""
        from .sysstats import LoopTimer, StatsReader

        reader = StatsReader()
        timer = LoopTimer()
        timer_task = asyncio.create_task(timer.run(), name="loop-timer")
        try:
            while True:
                stats.update(reader.details(), loop_time=timer.take())
                bridge.notify(*keys)
                await asyncio.sleep(self.cfg.mqtt.stats_interval)
        finally:
            timer_task.cancel()

    def _request_restart(self) -> None:
        """The "Restart" button: reboot the Pi through the root helper (see update_helper.py)."""
        task = asyncio.create_task(self._restart(), name="restart")
        self._tasks.append(task)

    async def _restart(self) -> None:
        logger.info("Restart requested from Home Assistant: rebooting the Pi")
        if self._run:
            self._run.restart_requested()
        try:
            proc = await asyncio.create_subprocess_exec(
                "sudo", "-n", self.cfg.updates.helper, "reboot",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            _, err = await proc.communicate()
            failed = proc.returncode != 0 and (err.decode(errors="replace").strip()
                                               or f"exit {proc.returncode}")
        except OSError as exc:
            failed = str(exc)
        if failed:
            logger.warning("Restart failed: %s (is install.sh's sudoers rule there?)", failed)
            if self._run:
                self._run.restart_requested(False)

    async def stop(self) -> None:
        if self._run:
            self._run.stopped()
        if self._photo_task:
            self._photo_task.cancel()
        for task in self._tasks:
            task.cancel()
        await asyncio.to_thread(self.screen.stop)

    @property
    def artwork_size(self) -> int:
        return max(64, min(1200, self.screen.artwork_side))

    # ------------------------------------------------------------------ state forwarding

    def _set_connection(self, connected: bool, server_name: str | None = None) -> None:
        self._connected = connected
        self._server_name = server_name if connected else None
        if not connected:
            self._playback = "stopped"
        self.screen.send("connection", connected, self._server_name)

    def _set_playback(self, playback: str) -> None:
        if playback != self._playback:
            self._playback = playback
            self.screen.send("playback", playback)

    def set_music_screen(self, screen: str) -> None:
        """What to show while music plays: "cover" or "photos" (can change at any time)."""
        self._music_screen = screen
        self.screen.send("music_screen", screen)

    def set_show_stats(self, show: bool) -> None:
        """CPU / RAM / temperature overlay on the screen (can change at any time)."""
        self._show_stats = show
        self.screen.send("show_stats", show)

    def set_party_qr(self, show: bool) -> None:
        """The guest QR code of Music Assistant's Party plugin on screen (can change at any
        time). The link comes from Music Assistant's API, so that needs its token."""
        self._party_qr = show
        if self._ma_api is not None:
            self._ma_api.set_party(show)
            return
        party = None
        if show:
            from .ma_api import party_unavailable

            party = party_unavailable("Set music_assistant.token for the Party QR code"
                                      if not self.cfg.music_assistant.token
                                      else "Set music_assistant.url for the Party QR code")
        self.screen.send("party", party)

    def set_wifi_qr(self, show: bool) -> None:
        """The QR code that logs a phone in to the WiFi network, on screen (can change at any
        time)."""
        from .wifi_qr import wifi_card

        self._wifi_qr = show
        card = wifi_card(self._wifi) if show else None
        if card is None:
            logger.info("WiFi QR code: off")
        elif card.data:  # not the password
            logger.info("WiFi QR code: network %s", self._wifi.ssid)
        else:
            logger.info("WiFi QR code: %s", card.text)
        self.screen.send("wifi", card)

    def set_wifi_ssid(self, ssid: str) -> None:
        """The network name of the WiFi QR code (from Home Assistant)."""
        if ssid != self._wifi.ssid:
            self._wifi.ssid = ssid
            if self._wifi_qr:
                self.set_wifi_qr(True)

    def set_wifi_password(self, password: str) -> None:
        """The password of the WiFi QR code (from Home Assistant; never logged)."""
        if password != self._wifi.password:
            self._wifi.password = password
            logger.info("WiFi QR code: password changed")
            if self._wifi_qr:
                self.set_wifi_qr(True)

    async def _sync_stats_loop(self) -> None:
        """Sendspin sync numbers for the corner overlay, only while it's shown."""
        while True:
            await asyncio.sleep(SYNC_STATS_INTERVAL_S)
            if not self._show_stats:
                continue
            try:
                stats = sync_tracker.snapshot(self._client, self.audio_handler)
            except Exception:  # noqa: BLE001 - never let the overlay hurt the audio
                logger.debug("Sync stats failed", exc_info=True)
                continue
            self.screen.send("sync", stats)

    def set_photos_url(self, url: str) -> None:
        """Switch to another Photo Frames slideshow (empty = no slideshow)."""
        url = url.strip()
        if url == self._photos_url:
            return
        logger.info("Photo Frames: URL changed to %s", url or "(none)")
        self._photos_url = url
        if self._photo_task:
            self._photo_task.cancel()
            self._photo_task = None
        self._on_photo(None, None, None)  # drop the old slideshow's photo
        self._start_photos()

    def _start_photos(self) -> None:
        # Also when idle.mode isn't "photos": the slideshow can be switched on during music.
        if not (self.screen.running and self._photos_url):
            return
        cfg = dataclasses.replace(self.cfg.photos, url=self._photos_url)
        fetcher = PhotoFrameFetcher(cfg, self._on_photo, self._photo_hold)
        self._photo_task = asyncio.create_task(fetcher.run(), name="photoframe")

    def _load_buffer_kb(self) -> None:
        assert self.state_dir is not None
        try:
            self.buffer_kb = max(0, int((self.state_dir / BUFFER_FILE).read_text().strip()))
        except (OSError, ValueError):
            return
        if self.buffer_kb != self.cfg.sendspin.buffer_kb:
            logger.info("Audio buffer: %d kB (set in Home Assistant)", self.buffer_kb)

    def set_buffer_kb(self, kb: int) -> None:
        """The "Audio buffer" select in Home Assistant. The size goes to Music Assistant when
        the player connects, so a change is saved and used from the next start (the Restart
        button), not straight away: it can be changed several times in a row."""
        kb = max(0, min(32768, int(kb)))
        if kb == self.buffer_kb:
            return
        self.buffer_kb = kb
        if self.state_dir is not None:
            try:
                (self.state_dir / BUFFER_FILE).write_text(f"{kb}\n")
            except OSError as exc:
                logger.warning("Audio buffer: could not save %d kB: %s", kb, exc)
        in_use = self.buffer_in_use_kb
        if in_use is None:
            logger.info("Audio buffer: %d kB", kb)
        elif kb == in_use:
            logger.info("Audio buffer: %d kB, the size in use: no restart needed", kb)
        else:
            logger.info("Audio buffer: %d kB from the next restart (%d kB until then)", kb,
                        in_use)
        self._notify_buffer()

    def buffer_sent(self, kb: int) -> None:
        """The player told Music Assistant its buffer size (when it connects)."""
        self.buffer_in_use_kb = kb
        self._notify_buffer()

    def _notify_buffer(self) -> None:
        """Home Assistant shows the size in use and whether a restart is needed (attributes)."""
        if self._bridge is not None:
            self._bridge.notify("audio_buffer")

    def _photo_hold(self) -> float:
        """Seconds the photo download should wait (0 = now): not while the player fills its
        buffer after a stream start, and not while music plays with the cover on screen (the
        photo isn't visible then; a fresh one comes as soon as it is)."""
        since = time.monotonic() - self._stream_started_at
        if since < PHOTO_HOLD_AFTER_STREAM_S:
            return PHOTO_HOLD_AFTER_STREAM_S - since
        if self._playback == "playing" and self._music_screen == "cover":
            return 5.0
        return 0.0

    def _set_media(self, **values: str | None) -> None:
        """Update Home Assistant's media sensors (only what changed is sent)."""
        changed = [k for k, v in values.items() if self._media.get(k) != v]
        self._media.update(values)
        if changed and self._bridge is not None:
            self._bridge.notify(*changed)

    def set_pairing_code(self, code: str | None) -> None:
        """The code Music Assistant asks for (None once paired): on the screen and in HA."""
        self.screen.send("pairing", code)
        self._set_media(pairing_code=code)
        if self._pairing_clear:
            self._pairing_clear.cancel()
            self._pairing_clear = None
        if code:
            self._pairing_clear = asyncio.create_task(self._forget_pairing_code(code))

    async def _forget_pairing_code(self, code: str) -> None:
        await asyncio.sleep(PAIRING_TIMEOUT_S)
        if self._media.get("pairing_code") == code:
            self._set_media(pairing_code=None)

    def _push_updates(self) -> None:
        """Send the update lines / live view to the screen soon. Coalesced: a running update
        can print many lines per second, the screen only needs a few redraws."""
        if self._updates_push is None:
            self._updates_push = asyncio.get_running_loop().call_later(
                UPDATES_PUSH_S, self._send_updates)

    def _send_updates(self) -> None:
        self._updates_push = None
        u = self._updates
        if u is None:
            return
        console = u.screen_console() if self.cfg.updates.show_progress else None
        msg = (u.screen_notice(), u.screen_summary(), console)
        if msg != self._updates_sent:
            self._updates_sent = msg
            self.screen.send("updates", *msg)

    def _on_photo(self, data: bytes | None, taken_at: float | None, place: str | None) -> None:
        self.screen.send("photo", data, taken_at, place)

    # ------------------------------------------------------------------ client wiring

    def attach(self, client: SendspinClient) -> None:
        self._client = client
        client.add_metadata_listener(self._on_metadata)
        client.add_group_update_listener(self._on_group_update)
        client.add_artwork_listener(self._on_artwork)
        client.add_disconnect_listener(self._on_disconnect)
        client.add_stream_start_listener(self._on_stream_start)

    def _on_stream_start(self, _message: object) -> None:
        self._stream_started_at = time.monotonic()

    def _mark_connected(self) -> None:
        info = self._client.server_info if self._client else None
        name = info.name if info else None
        if not self._connected or self._server_name != name:
            self._set_connection(True, name)

    def _on_disconnect(self) -> None:
        self._group_playback = None
        self._set_connection(False)
        self._set_media(track_title="", artist="", album="")

    def _on_group_update(self, payload: GroupUpdateServerPayload) -> None:
        self._mark_connected()
        if payload.playback_state is not None:
            self._group_playback = payload.playback_state.value
            self._set_playback(self._group_playback)

    def _on_metadata(self, payload: ServerStatePayload | None) -> None:
        self._mark_connected()
        md = getattr(payload, "metadata", None) if payload is not None else None
        if not isinstance(md, SessionUpdateMetadata) or not (md.title or md.artist):
            self.screen.send("track", None)
            self._set_media(track_title="", artist="", album="")
            return
        # As the server sends them, like on Sendspin's ESPHome players.
        self._set_media(track_title=md.title or "", artist=md.artist or "", album=md.album or "")
        progress_ms = duration_ms = None
        speed = 1000
        if md.progress is not None:
            speed = md.progress.playback_speed
            duration_ms = md.progress.track_duration or None
            pos = self._client.current_track_position() if self._client else None
            progress_ms = pos if pos is not None else md.progress.track_progress
        logger.debug("Metadata: %r", md)
        # anchor_mono is CLOCK_MONOTONIC, which is the same clock in the screen process.
        track = Track(
            title=md.title, artist=md.artist, album=md.album, album_artist=md.album_artist,
            artwork_url=md.artwork_url, year=md.year, progress_ms=progress_ms,
            duration_ms=duration_ms, speed=speed, anchor_mono=time.monotonic(),
        )
        self.screen.send("track", track)
        if md.progress is not None:
            # Playback speed 0 means paused, whatever the group state says (yet).
            if speed == 0 and self._playback == "playing":
                self._set_playback("paused")
            elif speed > 0 and self._group_playback in (None, "playing"):
                self._set_playback("playing")
        if md.artwork_url and md.artwork_url != self._art_url:
            self._art_url = md.artwork_url
            if self._art_url_task:
                self._art_url_task.cancel()
            self._art_url_task = asyncio.create_task(self._artwork_url_fallback(md.artwork_url))

    def _on_artwork(self, channel: int, data: bytes) -> None:
        if channel != 0:
            return
        self._art_received_at = time.monotonic()
        self.screen.send("artwork", data or None)

    async def _artwork_url_fallback(self, url: str) -> None:
        """If the server announces an artwork URL but never sends the image, fetch it."""
        started = time.monotonic()
        await asyncio.sleep(ARTWORK_URL_FALLBACK_S)
        if self._art_received_at >= started or not url.startswith(("http://", "https://")):
            return
        # Often the full-size original, right at a track start: rate limited like the photos.
        kbps = self.cfg.photos.download_kbps
        kbps = max(kbps, ARTWORK_MIN_KBPS) if kbps > 0 else 0
        try:
            timeout = aiohttp.ClientTimeout(total=None, connect=10, sock_read=15)
            async with netlimit.session(kbps, timeout) as session, session.get(url) as r:
                r.raise_for_status()
                data = await netlimit.read(r, kbps)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Artwork URL fallback failed: %s", exc)
            return
        if self._art_received_at < started and url == self._art_url and data:
            logger.info("Using artwork from URL (server sent no artwork image)")
            self.screen.send("artwork", data)


def check_sendspin() -> bool:
    """Log the sendspin version, and loudly when a release no longer has what we hook into
    (the audio would still play, but the screen would stay empty or the player act up)."""
    from importlib.metadata import PackageNotFoundError, version

    try:
        installed = version("sendspin")
    except PackageNotFoundError:
        installed = "?"
    missing = [n for n in SENDSPIN_HOOKS if not hasattr(daemon_mod.SendspinDaemon, n)]
    if missing:
        logger.error("sendspin %s no longer has %s, which sendspin-frame needs (last tested "
                     "with %s): the screen may not work. Install that version with: "
                     "uv pip install --python /opt/sendspin-frame/.venv/bin/python "
                     "sendspin==%s", installed, ", ".join(missing), TESTED_SENDSPIN,
                     TESTED_SENDSPIN)
        return False
    if installed != TESTED_SENDSPIN:
        logger.info("sendspin %s (sendspin-frame was last tested with %s)", installed,
                    TESTED_SENDSPIN)
    else:
        logger.info("sendspin %s", installed)
    return True


class FrameDaemon(daemon_mod.SendspinDaemon):
    """Upstream daemon + metadata/artwork roles + the screen."""

    runtime: FrameRuntime  # set by the CLI before the daemon is constructed

    async def run(self) -> int:
        # Where sendspin keeps its settings (--settings-dir; ~/.config/sendspin by default).
        settings_file = getattr(getattr(self._args, "settings", None), "_settings_file", None)
        self.runtime.state_dir = (Path(settings_file).parent if settings_file
                                  else Path.home() / ".config" / "sendspin")
        await self.runtime.start()
        try:
            return await super().run()
        finally:
            await self.runtime.stop()

    def _create_client(self) -> SendspinClient:
        original = daemon_mod.SendspinClient
        size = self.runtime.artwork_size

        def factory(*args, **kwargs) -> SendspinClient:
            roles = list(kwargs.get("roles", []))
            for role in (Roles.METADATA, Roles.ARTWORK):
                if role not in roles:
                    roles.append(role)
            kwargs["roles"] = roles
            support = kwargs.get("player_support")
            buffer_kb = self.runtime.buffer_kb
            self.runtime.buffer_sent(buffer_kb)
            if support is not None and buffer_kb > 0:
                # How far ahead Music Assistant may send: see SendspinConfig.buffer_kb.
                kwargs["player_support"] = dataclasses.replace(
                    support, buffer_capacity=buffer_kb * 1024)
                logger.info("Audio buffer: at most %d kB ahead (sendspin's default: %d kB)",
                            buffer_kb, support.buffer_capacity // 1024)
            kwargs.setdefault("artwork_channels", [
                ArtworkChannel(source=ArtworkSource.ALBUM, format=PictureFormat.JPEG,
                               width=size, height=size),
            ])
            return original(*args, **kwargs)

        daemon_mod.SendspinClient = factory  # type: ignore[misc]
        try:
            return super()._create_client()
        finally:
            daemon_mod.SendspinClient = original  # type: ignore[misc]

    async def _show_pairing_code(self, pairing_code: str | None, *, grouped: str | None) -> None:
        """Music Assistant asks for the code "shown on the device's screen": show it there."""
        await super()._show_pairing_code(pairing_code, grouped=grouped)
        self.runtime.set_pairing_code(grouped)

    def _attach_client(self, client: SendspinClient) -> None:
        super()._attach_client(client)
        self.runtime.sendspin_id = self._args.identity.peer_id
        self.runtime.audio_handler = self._audio_handler
        self.runtime.attach(client)
