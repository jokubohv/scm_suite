"""ETag precondition normalisation shared by HTTP ``If-Match`` parsers (BUG-038).

Production sits behind Caddy ``encode zstd gzip``, which rewrites entity tags by appending an
encoding suffix (e.g. ``"5-gzip"`` / ``W/"5-gzip"``). The API's ETags encode a numeric row version,
so the suffix is transport metadata, not part of the version.

``strip_etag_encoding_suffix`` removes only a known content-coding suffix from an already
unquoted/unwrapped opaque tag. Parsers still enforce the strict positive-integer version contract
(``*``, zero, negative and malformed values remain 422 ``PRECONDITION_INVALID``); only the encoding
suffix tolerated, so version semantics and 412-stale checks are unchanged.
"""

from __future__ import annotations

import re

ENCODING_SUFFIX_PATTERN = r"(?:-(?:gzip|zstd|br|deflate))?"
_ENCODING_SUFFIX_RE = re.compile(r"-(?:gzip|zstd|br|deflate)$", re.IGNORECASE)


def strip_etag_encoding_suffix(token: str) -> str:
    """Remove a trailing content-encoding suffix (``-gzip``/``-zstd``/``-br``/``-deflate``)."""
    return _ENCODING_SUFFIX_RE.sub("", token)


__all__ = ["ENCODING_SUFFIX_PATTERN", "strip_etag_encoding_suffix"]
