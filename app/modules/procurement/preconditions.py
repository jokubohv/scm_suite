"""If-Match / body-version precondition parsing for FS-08 procurement PATCH routes.

The routers accept an optional ``If-Match`` header on the eight editable-resource PATCH routes. The
header accepts a positive integer version (``3``), a quoted ETag (``"3"``) or a weak quoted ETag
(``W/"3"``). Malformed or contradictory preconditions raise :class:`PreconditionInvalid`
(``422 PRECONDITION_INVALID``) from the procurement validation error family.

Absence of both the header and a body ``version`` preserves the pre-existing unconditional update
path. When only a body ``version`` is supplied it is treated as the expected version, matching the
historical ``expected_version`` checks; when both are supplied they must agree.
"""

from __future__ import annotations

from typing import Any

from app.modules.procurement.errors import PreconditionInvalid


def parse_if_match_header(value: str | None) -> int | None:
    """Return the positive integer version encoded in ``If-Match``, or ``None`` when absent."""
    if value is None:
        return None
    raw = value.strip()
    if raw[:2].lower() == "w/":
        raw = raw[2:].strip()
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        raw = raw[1:-1].strip()
    from app.core.etag import strip_etag_encoding_suffix

    raw = strip_etag_encoding_suffix(raw)
    if not raw.isascii() or not raw.isdigit():
        raise PreconditionInvalid(
            "If-Match must be a positive integer version or quoted ETag",
            details={"field": "If-Match"},
        )
    version = int(raw)
    if version < 1:
        raise PreconditionInvalid("If-Match version must be >= 1", details={"field": "If-Match"})
    return version


def normalize_body_version(value: Any) -> int | None:
    """Return the positive integer body ``version`` precondition, or ``None`` when omitted."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise PreconditionInvalid("body version must be a positive integer", details={"field": "version"})
    if isinstance(value, int):
        version = value
    elif isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        version = int(value.strip())
    else:
        raise PreconditionInvalid("body version must be a positive integer", details={"field": "version"})
    if version < 1:
        raise PreconditionInvalid("body version must be >= 1", details={"field": "version"})
    return version


def resolve_expected_version(if_match: str | None, body_version: Any = None) -> int | None:
    """Resolve the optional ``If-Match`` header and optional body ``version`` into one precondition.

    * Neither supplied -> ``None`` (legacy unconditional update).
    * Both supplied and equal -> that version.
    * Both supplied and different -> ``422 PRECONDITION_INVALID``.
    * Only one supplied -> that version.
    """
    header_version = parse_if_match_header(if_match)
    normalized_body = normalize_body_version(body_version)
    if header_version is not None:
        if normalized_body is not None and normalized_body != header_version:
            raise PreconditionInvalid(
                "If-Match header and body version disagree",
                details={
                    "field": "If-Match",
                    "if_match": header_version,
                    "body_version": normalized_body,
                },
            )
        return header_version
    return normalized_body


__all__ = ["normalize_body_version", "parse_if_match_header", "resolve_expected_version"]
