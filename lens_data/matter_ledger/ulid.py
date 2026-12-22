"""Time-sortable monotonic Crockford Base32 ULID and short-code utilities (zero heavy imports)."""

from __future__ import annotations

import os
import time

_CROCKFORD_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_VALID_FIRST_CHARS = frozenset("01234567")
_VALID_BODY_CHARS = frozenset(_CROCKFORD_ALPHABET)
_HEX_CHARS = frozenset("0123456789abcdef")
_CROCKFORD_DEC = {ch: idx for idx, ch in enumerate(_CROCKFORD_ALPHABET)}
for _alias, _target in (("O", "0"), ("I", "1"), ("L", "1")):
    _CROCKFORD_DEC[_alias] = _CROCKFORD_DEC[_target]

_LAST_TS_MS = -1
_LAST_RAND_80 = 0
_MAX_TS_48 = (1 << 48) - 1
_MAX_RAND_80 = (1 << 80) - 1


def _encode_crockford(value: int, length: int) -> str:
    chars = ["0"] * length
    rem = value
    for idx in range(length - 1, -1, -1):
        chars[idx] = _CROCKFORD_ALPHABET[rem & 0x1F]
        rem >>= 5
    return "".join(chars)


def generate_ulid(ts_ms: int | None = None) -> str:
    """Generate a 26-char time-sortable monotonic ULID."""
    global _LAST_TS_MS, _LAST_RAND_80

    now_ms = int(time.time() * 1000) if ts_ms is None else int(ts_ms)
    if now_ms < 0 or now_ms > _MAX_TS_48:
        raise ValueError(f"ULID timestamp out of 48-bit range: {now_ms}")

    rand_int = int.from_bytes(os.urandom(10), "big")
    if ts_ms is None:
        if now_ms == _LAST_TS_MS:
            if _LAST_RAND_80 < _MAX_RAND_80:
                rand_int = _LAST_RAND_80 + 1
            else:
                now_ms += 1
        elif now_ms < _LAST_TS_MS:
            now_ms = _LAST_TS_MS
            if _LAST_RAND_80 < _MAX_RAND_80:
                rand_int = _LAST_RAND_80 + 1
            else:
                now_ms += 1
        _LAST_TS_MS = now_ms
        _LAST_RAND_80 = rand_int

    return _encode_crockford(now_ms, 10) + _encode_crockford(rand_int, 16)


def is_valid_ulid(value: str) -> bool:
    if not isinstance(value, str) or len(value) != 26:
        return False
    up = value.upper()
    return up[0] in _VALID_FIRST_CHARS and all(ch in _VALID_BODY_CHARS for ch in up[1:])


def ulid_timestamp_ms(value: str) -> int:
    if not is_valid_ulid(value):
        raise ValueError(f"Invalid ULID: {value!r}")
    acc = 0
    for ch in value[:10].upper():
        acc = (acc << 5) | _CROCKFORD_DEC[ch]
    return acc


def generate_matter_code() -> str:
    """Generate a 4-char human short code of the form m-xxxx."""
    return f"m-{os.urandom(2).hex()}"


def is_valid_matter_code(value: str) -> bool:
    if not isinstance(value, str):
        return False
    cleaned = value.strip().lower()
    return len(cleaned) == 6 and cleaned.startswith("m-") and all(ch in _HEX_CHARS for ch in cleaned[2:])


def normalize_matter_code(value: str) -> str:
    cleaned = value.strip().lower()
    if len(cleaned) == 6 and cleaned.startswith("m-") and all(ch in _HEX_CHARS for ch in cleaned[2:]):
        return cleaned
    if len(cleaned) == 4 and all(ch in _HEX_CHARS for ch in cleaned):
        return f"m-{cleaned}"
    return value.strip()
