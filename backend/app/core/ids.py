"""UUID v7 (RFC 9562) generated in the app (SPEC §5).

Python 3.12's stdlib has no uuid7, and adding a dependency for ~10 lines is not worth an
approval round. Time-ordered IDs keep btree inserts local.
"""

import os
import threading
import time
import uuid

_lock = threading.Lock()
_last_ms = 0
_counter = 0


def uuid7() -> uuid.UUID:
    """Return a UUID v7: 48-bit Unix ms timestamp, 12-bit counter (rand_a), 62 random bits.

    The counter keeps IDs from the same millisecond monotonic within this process
    (RFC 9562 §6.2 method 1)."""
    global _last_ms, _counter
    with _lock:
        now_ms = time.time_ns() // 1_000_000
        if now_ms > _last_ms:
            _last_ms = now_ms
            _counter = int.from_bytes(os.urandom(2), "big") & 0x7FF  # leave headroom
        else:
            _counter += 1
            if _counter > 0xFFF:
                # Counter exhausted: borrow the next millisecond to stay monotonic.
                _last_ms += 1
                _counter = 0
        ms = _last_ms
        counter = _counter

    rand_b = int.from_bytes(os.urandom(8), "big") & ((1 << 62) - 1)
    value = (ms & ((1 << 48) - 1)) << 80
    value |= 0x7 << 76  # version
    value |= counter << 64
    value |= 0b10 << 62  # variant
    value |= rand_b
    return uuid.UUID(int=value)
