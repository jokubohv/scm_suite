"""Offset cursor helper tests (Phase 1 paging; no DB)."""

from __future__ import annotations

import pytest

from app.core.pagination import PaginationError, clamp_limit, decode_offset_cursor, encode_offset_cursor


def test_cursor_roundtrip_and_default() -> None:
    assert decode_offset_cursor(None) == 0
    assert decode_offset_cursor("") == 0
    for offset in (0, 1, 100, 10_000):
        assert decode_offset_cursor(encode_offset_cursor(offset)) == offset


def test_malformed_or_negative_cursor_rejected() -> None:
    with pytest.raises(PaginationError):
        decode_offset_cursor("!!not-base64!!")
    with pytest.raises(PaginationError):
        decode_offset_cursor(encode_offset_cursor(0)[:-2] + "xx")
    with pytest.raises(PaginationError):
        encode_offset_cursor(-1)
    with pytest.raises(PaginationError):
        decode_offset_cursor("eyJvZmZzZXQiOiAtMX0")  # {"offset": -1}


def test_limit_clamped() -> None:
    assert clamp_limit(0) == 1
    assert clamp_limit(10) == 10
    assert clamp_limit(10_000) == 500
    assert clamp_limit("bad") == 100
