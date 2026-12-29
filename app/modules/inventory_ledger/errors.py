"""Typed inventory-ledger errors (SecurityError subclasses → platform problem+json envelope)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.core.security.errors import SecurityError


class LedgerError(SecurityError):
    code = "LEDGER_ERROR"


class ValidationFailed(LedgerError):
    code = "VALIDATION_FAILED"
    http_status = 422


class TransactionNotFound(LedgerError):
    code = "NOT_FOUND"
    http_status = 404


class InsufficientAvailable(LedgerError):
    code = "INSUFFICIENT_AVAILABLE"
    http_status = 409


class InsufficientOnHand(LedgerError):
    code = "INSUFFICIENT_ON_HAND"
    http_status = 409


class InsufficientStock(LedgerError):
    """A bin-level on-hand position would go negative (T-29 / bin projection guard, BUG-002)."""

    code = "INSUFFICIENT_STOCK"
    http_status = 409


class NegativeInventoryBlocked(LedgerError):
    code = "POLICY_VIOLATION"
    http_status = 409


class InvalidStateTransition(LedgerError):
    code = "INVALID_STATE_TRANSITION"
    http_status = 409


class DependentDocuments(LedgerError):
    code = "DEPENDENT_DOCUMENTS"
    http_status = 409


class IdempotencyConflict(LedgerError):
    code = "IDEMPOTENCY_KEY_REUSED"
    http_status = 409


class UnsupportedPostingType(LedgerError):
    code = "UNSUPPORTED_GENERIC_POSTING_TYPE"
    http_status = 422


class StaleVersion(LedgerError):
    code = "STALE_VERSION"
    http_status = 412


class PreconditionInvalid(LedgerError):
    """An ``If-Match`` / version precondition is malformed (422, distinct from 412 stale)."""

    code = "PRECONDITION_INVALID"
    http_status = 422


class IdempotencyKeyRequired(LedgerError):
    code = "IDEMPOTENCY_KEY_REQUIRED"
    http_status = 400


class ProhibitedWorksheetItem(LedgerError):
    """T-08 prohibition: numbered (lot/serial), consigned/non-owned, or inactive items cannot use a worksheet.

    NetSuite: serialized/lot-numbered items use the Inventory Adjustment form only; consigned items
    cannot be added to an Inventory Worksheet; inactive items cannot be added either.
    """

    code = "PROHIBITED_WORKSHEET_ITEM"
    http_status = 422


class InvalidWorksheetType(LedgerError):
    """Only the absolute worksheet type is supported (DATA-MODEL / FS-04)."""

    code = "INVALID_WORKSHEET_TYPE"
    http_status = 422


class WorksheetLineLimitExceeded(LedgerError):
    """NetSuite: an Inventory Worksheet holds at most 1,000 line items."""

    code = "WORKSHEET_LINE_LIMIT_EXCEEDED"
    http_status = 422


class WorksheetSnapshotDrift(LedgerError):
    """T-08 post re-read found the on-hand snapshot changed beyond the configured tolerance.

    FS-04 §5.14: a worksheet line captures ``system_qty`` at line creation/lock; at post the live
    aggregate on-hand is re-read under the header lock and must still match the snapshot within
    ``inventory.worksheet.snapshot_tolerance`` (default ``0.000000000001``). The posting is rejected
    and no T-08 transaction is written; refresh the snapshot (PATCH the DRAFT lines or void and
    recreate the worksheet) before posting again.
    """

    code = "WORKSHEET_SNAPSHOT_DRIFT"
    http_status = 409


class ApprovalDefinitionMissing(LedgerError):
    """No enabled declarative FS-00 approval definition matches the worksheet to submit."""

    code = "APPROVAL_DEFINITION_MISSING"
    http_status = 409


class ApprovalRequesterRequired(LedgerError):
    """Submitting a worksheet for declarative approval requires an authenticated requester."""

    code = "APPROVAL_REQUESTER_REQUIRED"
    http_status = 409


class ApprovalActorRequired(LedgerError):
    """Approving/rejecting a worksheet with a linked approval request requires an approver."""

    code = "APPROVAL_ACTOR_REQUIRED"
    http_status = 409


class ApprovalRequestMissing(LedgerError):
    """The worksheet has no linked FS-00 approval request to complete or verify."""

    code = "APPROVAL_REQUEST_MISSING"
    http_status = 404


class ApprovalRequired(LedgerError):
    """Posting an APPROVED worksheet requires its linked approval request to be APPROVED."""

    code = "APPROVAL_REQUIRED"
    http_status = 409


class ApprovalTerminal(LedgerError):
    """The linked approval request is already terminal; a rejected worksheet cannot be resubmitted."""

    code = "APPROVAL_TERMINAL"
    http_status = 409


def ledger_error(
    message: str,
    *,
    code: str,
    http_status: int = 409,
    details: Mapping[str, Any] | None = None,
) -> LedgerError:
    """Build a LedgerError with an explicit HTTP status (SecurityError sets code only)."""
    error = LedgerError(message, code=code, details=details)
    error.http_status = http_status
    return error


__all__ = [
    "ApprovalActorRequired",
    "ApprovalDefinitionMissing",
    "ApprovalRequestMissing",
    "ApprovalRequired",
    "ApprovalRequesterRequired",
    "ApprovalTerminal",
    "ledger_error",
    "DependentDocuments",
    "IdempotencyConflict",
    "IdempotencyKeyRequired",
    "InsufficientAvailable",
    "InsufficientOnHand",
    "InvalidStateTransition",
    "InvalidWorksheetType",
    "StaleVersion",
    "LedgerError",
    "NegativeInventoryBlocked",
    "PreconditionInvalid",
    "ProhibitedWorksheetItem",
    "TransactionNotFound",
    "UnsupportedPostingType",
    "ValidationFailed",
    "WorksheetSnapshotDrift",
    "WorksheetLineLimitExceeded",
]
