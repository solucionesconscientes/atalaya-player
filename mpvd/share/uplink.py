"""B · the host's real upload, measured once when the room opens, and the number of guests it carries.

ADR-082 measured with Cloudflare's ``__up`` endpoint; the same one is used here: one POST of ~1 MB, timed from the
moment the body starts going out (the connection and TLS are set up before, so the handshake is not billed as slow
upload). One megabyte is a short test and TCP is still in slow start: it under-reads fast lines and is exact enough
on home ones, which is where the number matters. shortcut: one sample, no averaging; upgrade to three samples if
people report a room that is too small on fibre.

Nothing is invented: a failed measurement is ``None`` and the room keeps its default size and says «sin dato»."""

from __future__ import annotations

import http.client
import math
import os
import time
from urllib.parse import urlsplit

UPLINK_URL = "https://speed.cloudflare.com/__up"
UPLINK_BYTES = 1_000_000
UPLINK_TIMEOUT = 10.0
UPLINK_TTL = 3600.0         # a measurement is reused for an hour
UPLINK_FAIL_TTL = 300.0     # a failed one is not retried on every room, but not kept for an hour either
USABLE = 0.7                # the rest is for the guests' requests, the tunnel's overhead and the host's own use
DISABLE_ENV = "MPVD_SHARE_UPLINK"   # "0": do not measure (tests: no network); the room says «sin dato»


def measure(url: str = UPLINK_URL, nbytes: int = UPLINK_BYTES, timeout: float = UPLINK_TIMEOUT) -> float | None:
    """Upload speed in Mb/s, or None when it could not be measured (blocking: call it in a thread)."""
    if os.environ.get(DISABLE_ENV) == "0":
        return None
    parts = urlsplit(url)
    cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = cls(parts.hostname or "", parts.port, timeout=timeout)
    try:
        conn.connect()
        started = time.monotonic()
        conn.request("POST", parts.path or "/", body=b"0" * nbytes,
                     headers={"Content-Type": "application/octet-stream", "Content-Length": str(nbytes)})
        resp = conn.getresponse()
        resp.read()
        elapsed = time.monotonic() - started
        if resp.status >= 400 or elapsed <= 0:
            return None
        return round(nbytes * 8 / elapsed / 1e6, 2)
    except (OSError, http.client.HTTPException):
        return None
    finally:
        conn.close()


def usable_mbps(mbps: float) -> float:
    return mbps * USABLE


def seats(mbps: float, kbps: int) -> int:
    """How many guests ``kbps`` each fit in ``USABLE`` of ``mbps`` of upload. Never below 1: the host's own guest."""
    return max(1, math.floor(usable_mbps(mbps) * 1000 / max(1, kbps)))
