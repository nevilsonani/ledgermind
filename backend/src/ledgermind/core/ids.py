"""Prefixed ULID identifiers.

ULIDs sort by creation time (keeping B-tree inserts append-only) and carry a
human-readable prefix so an invoice id (``inv_...``) can never be mistaken for a
vendor id (``ven_...``) in a log, a URL, or a support call.
"""

from __future__ import annotations

import os
import threading
import time

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_LOCK = threading.Lock()
_LAST_MS = 0
_LAST_RANDOM = 0
_RANDOM_MAX = (1 << 80) - 1


def _encode(value: int, length: int) -> str:
    chars = []
    for _ in range(length):
        chars.append(_CROCKFORD[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


def ulid(now_ms: int | None = None) -> str:
    global _LAST_MS, _LAST_RANDOM
    with _LOCK:
        ms = now_ms if now_ms is not None else int(time.time() * 1000)
        if ms == _LAST_MS:
            if _LAST_RANDOM >= _RANDOM_MAX:
                ms += 1
                _LAST_MS = ms
                _LAST_RANDOM = int.from_bytes(os.urandom(10), "big")
            else:
                _LAST_RANDOM += 1
        else:
            _LAST_MS = ms
            _LAST_RANDOM = int.from_bytes(os.urandom(10), "big")
        return _encode(ms, 10) + _encode(_LAST_RANDOM, 16)


def new_id(prefix: str) -> str:
    return f"{prefix}_{ulid()}"
