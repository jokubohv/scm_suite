"""Shared optional ``If-Match`` helpers for FS-00 admin PATCH routes.

Standard used by the FS-00 admin routes enforced in the R-12 follow-up (users, SSO connections,
roles, flags/feature-flags and tenant settings):

* absent header -> ``None`` (legacy unconditional behaviour is preserved);
* positive integer version (``3``), quoted ETag (``"3"``) or weak ETag (``W/"3"``) accepted;
* malformed / zero / negative / ``*`` -> ``422 PRECONDITION_INVALID``;
* stale -> ``412 STALE_VERSION`` with ``{resource, expected_version, current_version}`` details.

The pre-existing FS-00 routes keep their module-specific stale conventions (platform-config
currencies/custom-fields and tenant-configuration: 412 ``PRECONDITION_FAILED``; platform-extras
approval-definitions/number-sequences: 409 ``VERSION_CONFLICT``; platform-admin tenants:
412 ``STALE_VERSION`` with 422 ``VALIDATION_FAILED`` for malformed).
"""

from __future__ import annotations

import re
from typing import Annotated, NoReturn

from fastapi import Header, HTTPException

from app.core.repositories.platform_concurrency import StaleVersionError

IfMatch = Annotated[str | None, Header(alias="If-Match")]

_POSITIVE_INTEGER = re.compile(r"[1-9][0-9]*")
_INVALID_MESSAGE = 'If-Match must be a positive integer version or quoted ETag (e.g. 3, "3", W/"3")'


def precondition_invalid(message: str = _INVALID_MESSAGE) -> NoReturn:
    raise HTTPException(
        status_code=422,
        detail={"code": "PRECONDITION_INVALID", "message": message, "details": {"field": "If-Match"}},
    )


def parse_if_match(if_match: str | None) -> int | None:
    """Parse an optional ``If-Match`` header into a positive integer version (or ``None``)."""
    if if_match is None:
        return None
    raw = if_match.strip()
    weak = False
    if raw[:2].upper() == "W/":
        weak = True
        raw = raw[2:].strip()
    if raw.startswith('"') or raw.endswith('"'):
        if len(raw) < 2 or not (raw.startswith('"') and raw.endswith('"')):
            precondition_invalid()
        raw = raw[1:-1]
    elif weak:
        # Weak ETags are only valid in the quoted ``W/"N"`` form.
        precondition_invalid()
    from app.core.etag import strip_etag_encoding_suffix

    raw = strip_etag_encoding_suffix(raw)
    if not _POSITIVE_INTEGER.fullmatch(raw):
        precondition_invalid()
    return int(raw)


def stale_version(exc: StaleVersionError) -> HTTPException:
    """Map a repository :class:`StaleVersionError` to a ``412 STALE_VERSION`` problem response."""
    return HTTPException(
        status_code=412,
        detail={"code": "STALE_VERSION", "message": exc.message, "details": exc.details},
    )


def stale_http(resource: str, *, expected_version: int, current_version: int) -> HTTPException:
    return stale_version(
        StaleVersionError(resource=resource, expected_version=expected_version, current_version=current_version)
    )


def require_matching_version(resource: str, expected_version: int | None, current_version: int) -> None:
    """Pre-check an optional ``If-Match`` against an already-read row version (no writes)."""
    if expected_version is not None and int(expected_version) != int(current_version):
        raise stale_http(resource, expected_version=int(expected_version), current_version=int(current_version))


__all__ = [
    "IfMatch",
    "parse_if_match",
    "precondition_invalid",
    "require_matching_version",
    "stale_http",
    "stale_version",
]
