"""Zero-dependency Crockford Base32 ULID generator and validator."""

from __future__ import annotations

import os
import re
import time

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")


def _encode_base32(value: int, length: int) -> str:
    chars = []
    for _ in range(length):
        chars.append(_ALPHABET[value & 31])
        value >>= 5
    return "".join(reversed(chars))


def new_ulid(timestamp_ms: int | None = None) -> str:
    """Generate a 26-character Crockford Base32 ULID."""
    ts = int(time.time() * 1000) if timestamp_ms is None else timestamp_ms
    ts &= (1 << 48) - 1
    rand_int = int.from_bytes(os.urandom(10), "big")
    return _encode_base32(ts, 10) + _encode_base32(rand_int, 16)


def is_valid_ulid(value: str) -> bool:
    return bool(_ULID_RE.match(value))
