"""Native client for the Nextcloud "Photo Frames" app (no browser needed).

The app exposes the frame's current photo at  <frame url>/image  (public, no login). The server
decides which photo is current and announces when it changes through the `Expires` header, so
we fetch the image, sleep until it expires, and fetch again - exactly what the app's own web
page does, minus the browser.

On a Pi Zero's WiFi a photo download competes with the music, so downloads are rate limited
(`photos.download_kbps`) and can be held back (`hold`: e.g. while the photo isn't on screen,
or while the player fills its buffer at the start of a track).
"""

from __future__ import annotations

import asyncio
import email.utils
import hashlib
import io
import logging
import time
import urllib.parse
from collections.abc import Callable

import aiohttp
from PIL import Image, ImageOps

from . import netlimit
from .config import PhotosConfig

logger = logging.getLogger(__name__)

MAX_SLEEP = 3600


def image_url(frame_url: str) -> str:
    url = frame_url.strip().rstrip("/")
    return url if url.endswith("/image") else url + "/image"


def decode_photo(data: bytes, max_size: tuple[int, int]) -> Image.Image:
    img = Image.open(io.BytesIO(data))
    # JPEG "draft" mode decodes directly at 1/2, 1/4 or 1/8 scale: a big speed-up on a Pi Zero.
    side = max(max_size)
    img.draft("RGB", (side, side))
    img = ImageOps.exif_transpose(img).convert("RGB")
    img.thumbnail((side, side), Image.Resampling.LANCZOS)
    return img


# Called with (jpeg bytes or None, taken-at unix time, place).
PhotoCallback = Callable[[bytes | None, float | None, str | None], None]


class PhotoFrameFetcher:
    """Downloads the frame's current photo; decoding happens in the screen process."""

    def __init__(self, cfg: PhotosConfig, on_photo: PhotoCallback,
                 hold: Callable[[], float] | None = None) -> None:
        self.cfg = cfg
        self.on_photo = on_photo
        # Seconds to wait before downloading (0 = go ahead); asked again after each wait.
        self.hold = hold or (lambda: 0.0)
        self.url = image_url(cfg.url)
        self._last_hash: str | None = None

    async def _wait_until_allowed(self) -> None:
        held = False
        while (wait := self.hold()) > 0:
            if not held:
                logger.debug("Photo Frames: download held back")
                held = True
            await asyncio.sleep(min(wait, 5.0))

    async def run(self) -> None:
        logger.info("Photo Frames: polling %s", self.url)
        # No total limit: a big photo at a limited rate can take a while; a stall can't.
        timeout = aiohttp.ClientTimeout(total=None, connect=15, sock_read=30)
        ssl = None if self.cfg.verify_tls else False
        backoff = 10.0
        async with netlimit.session(self.cfg.download_kbps, timeout) as session:
            while True:
                try:
                    await self._wait_until_allowed()
                    delay = await self._fetch(session, ssl)
                    backoff = 10.0
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - keep polling whatever happens
                    logger.warning("Photo Frames: fetch failed (%s), retrying in %.0fs", exc, backoff)
                    delay = backoff
                    backoff = min(backoff * 2, 600)
                await asyncio.sleep(delay)

    async def _fetch(self, session: aiohttp.ClientSession, ssl) -> float:
        async with session.get(self.url, ssl=ssl, headers={"Cache-Control": "no-cache"}) as resp:
            if resp.status == 404:
                logger.warning("Photo Frames: no photo available (empty album or wrong URL)")
                self.on_photo(None, None, None)
                self._last_hash = None
                return 300
            resp.raise_for_status()
            data = await netlimit.read(resp, self.cfg.download_kbps)
            headers = resp.headers

        delay = float(self.cfg.min_refresh)
        if expires := headers.get("Expires"):
            try:
                exp = email.utils.parsedate_to_datetime(expires).timestamp()
                delay = max(delay, min(MAX_SLEEP, exp - time.time() + 2))
            except (TypeError, ValueError):
                logger.debug("Unparseable Expires header: %s", expires)

        digest = hashlib.sha1(data).hexdigest()
        if digest == self._last_hash:
            return delay
        self._last_hash = digest

        taken_at = None
        try:
            ts = float(headers.get("X-Photo-Timestamp", "") or 0)
            taken_at = ts if ts > 0 else None
        except ValueError:
            pass
        place = urllib.parse.unquote(headers.get("X-Photo-Place", "") or "") or None
        self.on_photo(data, taken_at, place)
        logger.info("Photo Frames: new photo (%d kB), next check in %.0fs", len(data) // 1024, delay)
        return delay
