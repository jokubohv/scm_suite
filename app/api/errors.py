"""problem+json error envelope and exception handlers (FS-00 API conventions)."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DataError, IntegrityError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.context import get_request_context
from app.core.security.errors import AuthenticationError, SecurityError

PROBLEM_MEDIA_TYPE = "application/problem+json"
log = logging.getLogger(__name__)


def problem_response(
    request: Request,
    status_code: int,
    code: str,
    message: str,
    details: list[dict[str, Any]] | dict[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    ctx = get_request_context()
    correlation_id = ctx.correlation_id if ctx else getattr(request.state, "correlation_id", None) or request.headers.get("X-Request-ID")
    trace_id = ctx.trace_id if ctx else getattr(request.state, "trace_id", None) or request.headers.get("X-Trace-ID")
    raw_details = details or []
    if isinstance(raw_details, dict):
        detail_list: list[dict[str, Any]] = [raw_details] if raw_details else []
    else:
        detail_list = raw_details
    payload: dict[str, Any] = {
        "type": "about:blank",
        "title": code,
        "status": status_code,
        "code": code,
        "message": message,
        "details": detail_list,
        "correlation_id": correlation_id,
        "trace_id": trace_id,
    }
    response = JSONResponse(status_code=status_code, content=payload, media_type=PROBLEM_MEDIA_TYPE)
    if correlation_id:
        response.headers["X-Request-ID"] = correlation_id
    if trace_id:
        response.headers["X-Trace-ID"] = trace_id
    if isinstance(details, dict):
        response.headers["WWW-Authenticate"] = "Bearer"
    # BUG-043: preserve headers set on HTTPException (e.g. ``WWW-Authenticate: ApiKey`` on the
    # OpenAPI 401 challenge) instead of dropping them in the custom problem+json envelope.
    if headers:
        for name, value in headers.items():
            if name.lower() == "www-authenticate" or name.lower() not in {
                "content-type",
                "content-length",
                "x-request-id",
                "x-trace-id",
            }:
                response.headers[name] = value
    return response


def _pg_sqlstate(exc: BaseException) -> str | None:
    """Best-effort SQLSTATE extraction from SQLAlchemy/asyncpg exceptions."""
    orig = getattr(exc, "orig", None)
    for candidate in (orig, getattr(orig, "__cause__", None)):
        state = getattr(candidate, "sqlstate", None) or getattr(candidate, "pgcode", None)
        if state:
            return str(state)
    return None


def _constraint_name(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", None)
    for candidate in (orig, getattr(orig, "__cause__", None)):
        name = getattr(candidate, "constraint_name", None)
        if name:
            return str(name)
        diag = getattr(candidate, "diag", None)
        if diag is not None and getattr(diag, "constraint_name", None):
            return str(diag.constraint_name)
    return None


def _db_error_response(request: Request, exc: Exception) -> JSONResponse:
    """Map DB constraint/data failures to stable 4xx problem responses (BUG-036).

    Handlers are expected to validate input first; this is the safety net so a missed validation
    yields an actionable 409/422 instead of a 500 INTERNAL_ERROR. Constraint names are never
    echoed to the caller (no schema leaks); a bounded ``kind`` is included in details.
    """
    if isinstance(exc, IntegrityError):
        state = _pg_sqlstate(exc)
        constraint = _constraint_name(exc) or ""
        if state == "23505":
            if "vendor" in constraint:
                return problem_response(
                    request, 409, "DUPLICATE_DOCUMENT", "a record with the same unique value already exists",
                    [{"kind": "unique_violation"}],
                )
            return problem_response(
                request, 409, "CONFLICT", "a record with the same unique value already exists",
                [{"kind": "unique_violation"}],
            )
        if state in {"23503", "23502", "23514"}:
            return problem_response(
                request, 422, "VALIDATION_FAILED", "request violates a data constraint",
                [{"kind": {"23503": "foreign_key_violation", "23502": "not_null_violation", "23514": "check_violation"}[state]}],
            )
        return problem_response(
            request, 409, "CONFLICT", "request conflicts with existing data", [{"kind": "integrity_violation"}]
        )
    state = _pg_sqlstate(exc)
    if state in {"22001", "22003", "22007", "22008", "22P02", "22000"} or isinstance(exc, DataError):
        return problem_response(
            request, 422, "VALIDATION_FAILED", "request contains an invalid value", [{"kind": "invalid_value"}]
        )
    log.exception("database error escaped handler", exc_info=exc)
    return problem_response(request, 500, "INTERNAL_ERROR", "An internal error occurred")


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(SecurityError)
    async def _security_error(request: Request, exc: SecurityError) -> JSONResponse:
        return problem_response(
            request,
            exc.http_status,
            exc.code,
            exc.message,
            dict(exc.details) if exc.details else None,
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = "HTTP_ERROR"
        message = str(exc.detail)
        details: list[dict[str, Any]] | dict[str, Any] = []
        if isinstance(exc.detail, dict):
            code = str(exc.detail.get("code", code))
            message = str(exc.detail.get("message", message))
            raw = exc.detail.get("details")
            if isinstance(raw, list | dict):
                details = raw
            elif raw:
                details = [{"detail": raw}]
        return problem_response(request, exc.status_code, code, message, details, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        details = [{"loc": list(item.get("loc", [])), "msg": item.get("msg", ""), "type": item.get("type", "")} for item in exc.errors()]
        # A missing mandatory Idempotency-Key is a client command error with a long-standing stable
        # code (400 IDEMPOTENCY_KEY_REQUIRED), not a generic body-validation 422. The header is now
        # declared required in OpenAPI for the item-master/ledger write surfaces; keep the error
        # contract consistent for callers while the framework rejects the request before the handler.
        for error in exc.errors():
            loc = tuple(error.get("loc") or ())
            if (
                error.get("type") == "missing"
                and len(loc) >= 2
                and str(loc[0]).lower() == "header"
                and str(loc[1]).lower() == "idempotency-key"
            ):
                return problem_response(
                    request, 400, "IDEMPOTENCY_KEY_REQUIRED", "Idempotency-Key header is required", details
                )
        return problem_response(request, 422, "VALIDATION_ERROR", "Request validation failed", details)

    @app.exception_handler(AuthenticationError)
    async def _authentication_error(request: Request, exc: AuthenticationError) -> JSONResponse:
        return problem_response(request, exc.http_status, exc.code, exc.message, dict(exc.details) if exc.details else None)

    @app.exception_handler(IntegrityError)
    async def _integrity_error(request: Request, exc: IntegrityError) -> JSONResponse:
        return _db_error_response(request, exc)

    @app.exception_handler(DataError)
    async def _data_error(request: Request, exc: DataError) -> JSONResponse:
        return _db_error_response(request, exc)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        # asyncpg DBAPI errors raised through SQLAlchemy may not always be wrapped in
        # IntegrityError/DataError subclasses; classify by SQLSTATE before returning 500.
        state = _pg_sqlstate(exc)
        if state in {
            "23505", "23503", "23502", "23514", "22001", "22003", "22007", "22008", "22P02", "22000",
        }:
            return _db_error_response(request, exc)
        log.exception("unhandled error", exc_info=exc)
        return problem_response(request, 500, "INTERNAL_ERROR", "An internal error occurred")
