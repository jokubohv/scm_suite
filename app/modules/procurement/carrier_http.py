"""Bounded transport and the carrier-independent information we allow into SCM."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Literal

import httpx

_HOSTS = {"apis.usps.com", "onlinetools.ups.com", "apis.fedex.com", "api-eu.dhl.com"}
_MAX_BYTES = 1_048_576


@dataclass(frozen=True)
class Scan:
    status: str
    at: datetime


@dataclass(frozen=True)
class Snapshot:
    status: str
    at: datetime | None
    eta: date | None
    events: tuple[Scan, ...] = ()


class TrackingError(Exception):
    def __init__(self, code: str, retry_after: int = 0):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


def _retry_after(value: str) -> int:
    try:
        delay = (
            int(value)
            if value.isdecimal()
            else int((parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()) + 1
        )
        return max(0, min(delay, 86400 * 30))
    except (ValueError, OverflowError, TypeError):
        return 0


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise TrackingError("INVALID_RESPONSE")
    return result


class CarrierHTTP:
    """One client per company and carrier. Do not log URLs, headers or response bodies."""

    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        self._token: tuple[str, dict[str, str], float, str] | None = None

    async def json(self, method: str, url: str, **kwargs: Any) -> Any:
        target = httpx.URL(url)
        if target.scheme != "https" or target.host not in _HOSTS or target.userinfo or target.port not in (443, None):
            raise TrackingError("INVALID_REQUEST")
        try:
            async with self.client.stream(method, target, follow_redirects=False, **kwargs) as response:
                status = response.status_code
                if not 200 <= status < 300:
                    if status in (401, 403):
                        self._token = None
                    code = {401: "UNAUTHORIZED", 403: "UNAUTHORIZED", 404: "NOT_FOUND", 429: "RATE_LIMITED"}.get(status)
                    raise TrackingError(
                        code or ("UNAVAILABLE" if status >= 500 else "REJECTED"),
                        _retry_after(response.headers.get("retry-after", "")),
                    )
                body = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    if len(body) + len(chunk) > _MAX_BYTES:
                        raise TrackingError("INVALID_RESPONSE")
                    body.extend(chunk)
                return json.loads(body, object_pairs_hook=_unique)
        except httpx.TimeoutException:
            raise TrackingError("TIMEOUT") from None
        except httpx.HTTPError:
            raise TrackingError("UNAVAILABLE") from None
        except (ValueError, RecursionError):
            raise TrackingError("INVALID_RESPONSE") from None

    async def oauth(self, url: str, profile: dict[str, str], style: Literal["basic", "json", "form"]) -> str:
        issued = time.monotonic()
        if self._token:
            endpoint, credentials, expires, cached_token = self._token
            if endpoint == url and credentials == profile and expires > issued:
                return cached_token
        data = {"grant_type": "client_credentials"}
        if style == "basic":
            body = await self.json("POST", url, data=data, auth=(profile["client_id"], profile["client_secret"]))
        else:
            data.update(client_id=profile["client_id"], client_secret=profile["client_secret"])
            body = await self.json("POST", url, **{"json" if style == "json" else "data": data})
        token = body.get("access_token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token or not token.isascii() or not token.isprintable() or " " in token:
            raise TrackingError("UNAUTHORIZED")
        ttl = str(body.get("expires_in", ""))
        if ttl.isdecimal() and len(ttl) <= 9 and int(ttl) > 60:
            self._token = (url, profile.copy(), issued + min(3600, int(ttl)) - 60, token)
        return token


def as_object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TrackingError("INVALID_RESPONSE")
    return value


def as_rows(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise TrackingError("INVALID_RESPONSE")
    return value


def one_result(value: Any) -> dict[str, Any]:
    rows = as_rows(value)
    if not rows:
        raise TrackingError("NOT_FOUND")
    if len(rows) != 1:
        raise TrackingError("AMBIGUOUS")
    return rows[0]


def aware_instant(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            instant = datetime.fromisoformat(value)
            if instant.tzinfo:
                return instant.astimezone(UTC)
        except (ValueError, OverflowError):
            pass
    return None
