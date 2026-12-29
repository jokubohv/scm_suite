"""Opaque offset cursor helpers for Phase 1 list pagination.

``Page.next_cursor`` is an opaque string. The Phase 1 list endpoints (balances, commitments, counts)
use a base64url JSON ``{"offset": N}`` cursor. It preserves each endpoint's existing ordering and is
deliberately simple; it is **not** a snapshot-consistent keyset cursor (concurrent inserts can shift
rows between pages). Callers must treat the value as opaque and pass it back unchanged.
"""

from __future__ import annotations

import base64
import json

__all__ = [
    "DEFAULT_LIMIT",
    "MAX_LIMIT",
    "PaginationError",
    "clamp_limit",
    "decode_offset_cursor",
    "encode_offset_cursor",
]

DEFAULT_LIMIT = 100
MAX_LIMIT = 500


class PaginationError(ValueError):
    """Malformed/negative cursor (callers map this to their domain 422 error)."""

    code = "INVALID_CURSOR"


def encode_offset_cursor(offset: int) -> str:
    """Encode a non-negative row offset as an opaque URL-safe cursor."""
    if offset < 0:
        raise PaginationError("offset must be >= 0")
    payload = json.dumps({"offset": int(offset)}, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_offset_cursor(cursor: str | None) -> int:
    """Decode an opaque cursor; ``None``/empty means first page. Reject anything malformed."""
    if cursor is None or cursor == "":
        return 0
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
        offset = int(data["offset"])
    except (ValueError, TypeError, KeyError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PaginationError("invalid pagination cursor") from exc
    if offset < 0:
        raise PaginationError("offset must be >= 0")
    return offset


def clamp_limit(limit: int, *, default: int = DEFAULT_LIMIT, maximum: int = MAX_LIMIT) -> int:
    """Clamp a public ``limit`` to [1, maximum]; non-integers fall back to the default."""
    try:
        value = int(limit)
    except (TypeError, ValueError):
        value = default
    return max(1, min(value, maximum))
