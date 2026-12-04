"""Music Assistant's own API: what kind of thing this player is playing, and from where.

Sendspin only sends title / artist / album. Music Assistant knows more: whether it's a song, a
radio station, a podcast episode or an audiobook, and the station / podcast / book name. This
connects to its websocket API (ws://<host>:8095/ws) with a long-lived token and follows our
player.

Our Sendspin connection is a "protocol player" in Music Assistant. The player you see in its UI
(which owns the queue) is a different one that lists our Sendspin id in `output_protocols`.

It also fetches the guest join link of the Party plugin (`party/url`, the link behind the QR
code of its dashboard) while the Party QR code is on screen. The plugin hands out the same code
until it expires ("Party Duration"), then a new one: asking every few minutes is cheap and
picks that up.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from .state import MediaInfo, QrCard

logger = logging.getLogger(__name__)

DEFAULT_PORT = 8095
FIND_PLAYER_RETRY_S = 30.0
REFRESH_DEBOUNCE_S = 0.3
PARTY_REFRESH_S = 300.0  # ask again for the join link (a new one once the old one expired)
PARTY_RETRY_S = 30.0  # after an error
# Music Assistant's API error codes (music_assistant_models.errors).
ERROR_INVALID_COMMAND = 12  # e.g. "party/url" without the Party plugin
ERROR_INSUFFICIENT_PERMISSIONS = 22

PARTY_TITLE = "Party QR code"  # above a card without a code
# Like the WiFi card ("WiFi: <network>", "Scan to join the WiFi"), so it's clear what the code
# is for, also with the Party plugin's name and text left blank.
PARTY_CARD_TITLE = "Party"
PARTY_CARD_TEXT = "Scan to add songs to the queue"


def party_unavailable(why: str) -> QrCard:
    """The Party card without a code, saying why."""
    return QrCard(None, PARTY_TITLE, why)


PARTY_WAITING = party_unavailable("Waiting for Music Assistant…")
PARTY_NO_PLUGIN = party_unavailable("Add the Party plugin in Music Assistant")
PARTY_NO_GUESTS = party_unavailable("Turn on guest access in the Party plugin")
PARTY_NO_PERMISSION = party_unavailable("The Music Assistant token may not use the Party plugin")


class AuthError(Exception):
    pass


class CommandError(RuntimeError):
    """Music Assistant answered a command with an error."""

    def __init__(self, message: str, code: Any) -> None:
        super().__init__(message)
        self.code = code


def party_from(url: Any, config: Any) -> QrCard:
    """What `party/url` and `party/config` answered, as the QR code to show."""
    if not isinstance(url, str) or not url:
        return PARTY_NO_GUESTS  # the plugin answers None while guest access is off
    config = config if isinstance(config, dict) else {}
    name = config.get("party_name")
    name = name.strip() if isinstance(name, str) else ""
    text = config.get("qr_text")
    text = text.strip() if isinstance(text, str) else ""
    return QrCard(url, f"{PARTY_CARD_TITLE}: {name}" if name else PARTY_CARD_TITLE,
                  text or PARTY_CARD_TEXT)


def api_url(url: str, sendspin_url: str) -> str | None:
    """The websocket URL from `music_assistant.url`, or else the host of `sendspin.server_url`."""
    if url:
        u = urlsplit(url if "://" in url else f"http://{url}")
        scheme = {"https": "wss", "wss": "wss"}.get(u.scheme, "ws")
        port = f":{u.port}" if u.port else f":{DEFAULT_PORT}"
        path = u.path.rstrip("/") or ""
        return f"{scheme}://{u.hostname}{port}{path if path.endswith('/ws') else path + '/ws'}"
    if sendspin_url:
        host = urlsplit(sendspin_url).hostname
        if host:
            return f"ws://{host}:{DEFAULT_PORT}/ws"
    return None


def _name(obj: Any) -> str | None:
    return obj.get("name") or None if isinstance(obj, dict) else None


def media_from_queue(queue: dict[str, Any] | None) -> MediaInfo | None:
    """Kind and source name from a PlayerQueue (its `current_item.media_item`)."""
    item = (queue or {}).get("current_item")
    if not isinstance(item, dict):
        return None
    mi = item.get("media_item") if isinstance(item.get("media_item"), dict) else {}
    sd = item.get("streamdetails") if isinstance(item.get("streamdetails"), dict) else {}
    mt = mi.get("media_type") or sd.get("media_type")
    if mt == "radio":
        return MediaInfo("radio", _name(mi) or item.get("name"))
    if mt == "podcast_episode":
        return MediaInfo("podcast", _name(mi.get("podcast")))
    if mt == "audiobook":
        return MediaInfo("audiobook", _name(mi) or item.get("name"))
    if mt == "track":
        return MediaInfo("music", _name(mi.get("album")))
    return None


def media_from_player(player: dict[str, Any]) -> MediaInfo | None:
    """Fallback without a queue (e.g. another source): only the kind is reliable."""
    media = player.get("current_media")
    if not isinstance(media, dict):
        return None
    kind = {"radio": "radio", "podcast_episode": "podcast", "audiobook": "audiobook",
            "track": "music"}.get(media.get("media_type") or "")
    return MediaInfo(kind) if kind else None


def find_player(players: list[dict[str, Any]], sendspin_id: str) -> dict[str, Any] | None:
    """The Music Assistant player that plays through our Sendspin connection."""
    ours = None
    for p in players:
        protocols = p.get("output_protocols") or []
        if p.get("type") != "protocol" and any(
            isinstance(o, dict) and o.get("output_protocol_id") == sendspin_id for o in protocols
        ):
            return p
        if p.get("player_id") == sendspin_id:
            ours = p  # not wrapped (yet): use the protocol player itself
    return ours


class MusicAssistantApi:
    """Keeps a connection to Music Assistant and reports `MediaInfo` for our player, plus the
    Party plugin's QR code while `set_party(True)`."""

    def __init__(self, url: str, token: str, sendspin_id: Callable[[], str | None],
                 on_media: Callable[[MediaInfo | None], None],
                 on_party: Callable[[QrCard | None], None] | None = None) -> None:
        self.url = url
        self.token = token
        self._sendspin_id = sendspin_id
        self._on_media = on_media
        self._on_party = on_party
        self._party_wanted = False
        self._party: QrCard | None = None  # as last reported
        self._party_wake = asyncio.Event()
        self._ids = itertools.count(1)
        self._pending: dict[str, asyncio.Future] = {}
        self._partial: dict[str, list] = {}  # results that come in several messages
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._player_id: str | None = None
        self._queue_id: str | None = None
        self._media: MediaInfo | None = None
        self._refresh_task: asyncio.Task | None = None

    async def run(self) -> None:
        backoff = 5.0
        while True:
            try:
                await self._session()
                backoff = 5.0
            except asyncio.CancelledError:
                raise
            except AuthError as exc:
                logger.error("Music Assistant API: %s. Check music_assistant.token.", exc)
                backoff = 600.0
                if self._party_wanted:
                    self._set_party(party_unavailable("Check music_assistant.token"))
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError, ConnectionError) as exc:
                logger.warning("Music Assistant API: %s; reconnecting in %.0fs", exc or
                               type(exc).__name__, backoff)
            except Exception:  # noqa: BLE001 - keep trying whatever happens
                logger.exception("Music Assistant API: unexpected error")
            self._set_media(None)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 300)

    # ------------------------------------------------------------------ connection

    async def _session(self) -> None:
        timeout = aiohttp.ClientTimeout(total=None, connect=15)
        async with aiohttp.ClientSession(timeout=timeout) as session, session.ws_connect(
            self.url, heartbeat=55, max_msg_size=0
        ) as ws:
            info = await ws.receive_json(timeout=15)
            if "server_id" not in info:
                raise ConnectionError(f"unexpected first message from {self.url}")
            self._ws = ws
            reader = asyncio.create_task(self._read(ws))
            try:
                result = await self._command("auth", token=self.token)
                if not (isinstance(result, dict) and result.get("authenticated")):
                    raise AuthError("not authenticated")
                logger.info("Music Assistant API: connected to %s (%s)",
                            info.get("name") or self.url, info.get("server_version"))
                self._player_id = self._queue_id = None
                party = asyncio.create_task(self._keep_party())
                try:
                    await self._find_player()
                    finder = asyncio.create_task(self._keep_finding())
                    try:
                        await reader
                    finally:
                        finder.cancel()
                finally:
                    party.cancel()
            finally:
                reader.cancel()
                self._ws = None
                for fut in self._pending.values():
                    if not fut.done():
                        fut.set_exception(ConnectionError("connection closed"))
                self._pending.clear()
                self._partial.clear()
                if self._refresh_task:
                    self._refresh_task.cancel()

    async def _read(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        async for msg in ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            try:
                data = msg.json()
            except ValueError:
                continue
            if "event" in data:
                self._on_event(data)
                continue
            message_id = str(data.get("message_id"))
            fut = self._pending.get(message_id)
            if fut is None or fut.done():
                continue
            if "error_code" in data:
                code, details = data.get("error_code"), data.get("details")
                message = f"{details} (error {code})"
                fut.set_exception(AuthError(message) if code in (20, 23)
                                  else CommandError(message, code))
            elif data.get("partial"):
                self._partial.setdefault(message_id, []).extend(data.get("result") or [])
            else:
                result = data.get("result")
                if message_id in self._partial:
                    result = [*self._partial.pop(message_id), *(result or [])]
                fut.set_result(result)
        raise ConnectionError("connection closed by Music Assistant")

    async def _command(self, command: str, **args: Any) -> Any:
        if self._ws is None:
            raise ConnectionError("not connected")
        message_id = str(next(self._ids))
        fut = asyncio.get_running_loop().create_future()
        self._pending[message_id] = fut
        try:
            await self._ws.send_json({"message_id": message_id, "command": command, "args": args})
            return await asyncio.wait_for(fut, 20)
        finally:
            self._pending.pop(message_id, None)

    # ------------------------------------------------------------------ our player

    async def _keep_finding(self) -> None:
        """Music Assistant only lists us a little while after the Sendspin connection."""
        while True:
            await asyncio.sleep(FIND_PLAYER_RETRY_S)
            if self._player_id is None:
                with contextlib.suppress(RuntimeError, asyncio.TimeoutError):
                    await self._find_player()

    async def _find_player(self) -> None:
        sendspin_id = self._sendspin_id()
        if not sendspin_id:
            return
        players = await self._command("players/all", return_protocol_players=True)
        player = find_player(players or [], sendspin_id)
        if player is None:
            logger.debug("Music Assistant API: player %s not found (yet)", sendspin_id)
            return
        if player["player_id"] != self._player_id:
            logger.info("Music Assistant API: following player %s (%s)",
                        player.get("display_name") or player.get("name"), player["player_id"])
        self._player_id = player["player_id"]
        await self._refresh(player)

    async def _refresh(self, player: dict[str, Any] | None = None) -> None:
        """Ask for our player's active queue and report what's playing."""
        if self._player_id is None:
            return
        queue = None
        with contextlib.suppress(RuntimeError):
            queue = await self._command("player_queues/get_active_queue",
                                        player_id=self._player_id)
        self._queue_id = queue.get("queue_id") if isinstance(queue, dict) else None
        media = media_from_queue(queue)
        if media is None and player is None:
            with contextlib.suppress(RuntimeError):
                player = await self._command("players/get", player_id=self._player_id)
        if media is None and isinstance(player, dict):
            media = media_from_player(player)
        self._set_media(media)

    def _schedule_refresh(self) -> None:
        if self._refresh_task and not self._refresh_task.done():
            return

        async def later() -> None:
            await asyncio.sleep(REFRESH_DEBOUNCE_S)  # bursts of events: ask once
            try:
                await self._refresh()
            except (ConnectionError, asyncio.TimeoutError, AuthError) as exc:
                logger.debug("Music Assistant API: refresh failed: %s", exc)

        self._refresh_task = asyncio.create_task(later())

    def _on_event(self, msg: dict[str, Any]) -> None:
        event, object_id, data = msg.get("event"), msg.get("object_id"), msg.get("data")
        if event == "queue_updated" and object_id and object_id == self._queue_id:
            self._set_media(media_from_queue(data) or self._media)
        elif event == "player_updated" and object_id == self._player_id:
            self._schedule_refresh()  # e.g. another queue / source became active
        elif event in ("player_added", "player_removed") and self._player_id is None:
            self._schedule_find()
        elif event == "providers_updated" and self._party_wanted:
            self._party_wake.set()  # e.g. the Party plugin added, or guest access switched

    def _schedule_find(self) -> None:
        async def find() -> None:
            with contextlib.suppress(ConnectionError, asyncio.TimeoutError, RuntimeError):
                await self._find_player()

        asyncio.create_task(find())

    def _set_media(self, media: MediaInfo | None) -> None:
        if media != self._media:
            self._media = media
            logger.debug("Music Assistant API: now playing %s", media)
            self._on_media(media)

    # ------------------------------------------------------------------ Party plugin

    def set_party(self, wanted: bool) -> None:
        """Show the Party QR code (fetch the join link and keep it fresh) or not."""
        self._party_wanted = wanted
        if not wanted:
            self._set_party(None)
            return
        if self._party is None and self._ws is None:
            self._set_party(PARTY_WAITING)  # until we're connected
        self._party_wake.set()

    async def _keep_party(self) -> None:
        """While connected: fetch the join link when asked to, and every few minutes."""
        while True:
            self._party_wake.clear()
            delay = PARTY_REFRESH_S
            if self._party_wanted:
                try:
                    party = await self._fetch_party()
                except ConnectionError:
                    return  # the session ends; the code on screen stays valid meanwhile
                except (RuntimeError, AuthError, asyncio.TimeoutError) as exc:
                    logger.warning("Music Assistant API: party link: %s", exc or "timeout")
                    delay = PARTY_RETRY_S
                else:
                    if self._party_wanted:  # not switched off while we asked
                        self._set_party(party)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._party_wake.wait(), delay)

    async def _fetch_party(self) -> QrCard:
        try:
            url = await self._command("party/url")
        except CommandError as exc:
            if exc.code == ERROR_INVALID_COMMAND:
                return PARTY_NO_PLUGIN
            if exc.code == ERROR_INSUFFICIENT_PERMISSIONS:
                return PARTY_NO_PERMISSION
            raise
        config = None
        if url:
            try:
                config = await self._command("party/config")
            except CommandError as exc:  # only the name and text are missing then
                logger.debug("Music Assistant API: party config: %s", exc)
        return party_from(url, config)

    def _set_party(self, party: QrCard | None) -> None:
        if party == self._party:
            return
        self._party = party
        if party is None:
            logger.info("Party QR code: off")
        elif party.data:  # not the join code itself: it lets anyone in as a guest
            logger.info("Party QR code: guest link on %s", urlsplit(party.data).netloc)
        else:
            logger.info("Party QR code: %s", party.text)
        if self._on_party is not None:
            self._on_party(party)
