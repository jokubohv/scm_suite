"""Shared optimistic-concurrency error for FS-00 admin repositories.

The FS-00 admin PATCH surface standardised in the If-Match tranche raises this from the repository
layer when a conditional version guard fails. Routers map it to HTTP ``412 STALE_VERSION`` with the
same ``{resource, expected_version, current_version}`` details shape used by the rest of the FS-00
admin surface. Repositories raise it *before* writing audit/outbox rows or mutating dependent state
(sessions, role assignments), so a stale attempt has no observable side effect.
"""

from __future__ import annotations

from typing import Any


class StaleVersionError(Exception):
    """An ``If-Match`` version precondition did not match the stored row version."""

    code = "STALE_VERSION"
    http_status = 412

    def __init__(
        self,
        *,
        resource: str,
        expected_version: int,
        current_version: int,
        message: str | None = None,
    ) -> None:
        self.resource = resource
        self.expected_version = int(expected_version)
        self.current_version = int(current_version)
        self.message = message or (
            f"{resource} version conflict: expected {self.expected_version}, current {self.current_version}"
        )
        super().__init__(self.message)

    @property
    def details(self) -> dict[str, Any]:
        return {
            "resource": self.resource,
            "expected_version": self.expected_version,
            "current_version": self.current_version,
        }


__all__ = ["StaleVersionError"]
