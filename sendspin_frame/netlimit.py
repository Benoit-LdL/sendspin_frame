"""Downloads that leave room for the music on a slow WiFi link (photos, cover art).

Reading slowly is not enough by itself: Linux would still take in the whole file at full
speed into a socket buffer of several MB. So the socket gets a small receive buffer before
it connects; then the TCP window closes while we pause, and the sender has to slow down to
the rate we read at.
"""

from __future__ import annotations

import asyncio
import socket
import time
from typing import Any

import aiohttp

RECV_BUFFER = 32 * 1024  # the kernel doubles it
CHUNK = 16 * 1024


def _small_buffer_socket(addr_info: Any) -> socket.socket:
    family, type_, proto, _, _ = addr_info
    sock = socket.socket(family=family, type=type_, proto=proto)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, RECV_BUFFER)
    except OSError:
        pass
    return sock


def session(kbps: int, timeout: aiohttp.ClientTimeout) -> aiohttp.ClientSession:
    """A session whose downloads can be slowed down by `read` (kbps 0 = no limit)."""
    if kbps <= 0:
        return aiohttp.ClientSession(timeout=timeout)
    try:
        connector = aiohttp.TCPConnector(socket_factory=_small_buffer_socket)
    except TypeError:  # aiohttp < 3.12: no socket_factory, the pacing alone has to do
        connector = aiohttp.TCPConnector()
    return aiohttp.ClientSession(timeout=timeout, connector=connector)


async def read(resp: aiohttp.ClientResponse, kbps: int) -> bytes:
    """The response body, read at most `kbps` kB/s (0 = as fast as it comes)."""
    if kbps <= 0:
        return await resp.read()
    rate = kbps * 1024
    data = bytearray()
    start = time.monotonic()
    async for chunk in resp.content.iter_chunked(CHUNK):
        data += chunk
        ahead = len(data) / rate - (time.monotonic() - start)
        if ahead > 0:
            await asyncio.sleep(ahead)
    return bytes(data)
