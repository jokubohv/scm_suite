"""Request-scoped context values (correlation, tenant, actor).

Security/token parsing fills tenant/user context after auth; logging and audit use these accessors.
"""

from __future__ import annotations

import contextvars
from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True, slots=True)
class RequestContext:
    correlation_id: str
    trace_id: str
    tenant_id: UUID | None = None
    user_id: UUID | None = None
    request_id: str | None = None


_context: contextvars.ContextVar[RequestContext | None] = contextvars.ContextVar("request_context", default=None)


def get_request_context() -> RequestContext | None:
    return _context.get()


def set_request_context(ctx: RequestContext) -> contextvars.Token[RequestContext | None]:
    return _context.set(ctx)


def reset_request_context(token: contextvars.Token[RequestContext | None]) -> None:
    _context.reset(token)


def audit_correlation() -> dict[str, str | None]:
    """Correlation columns for ``platform.audit_event`` writers (BUG-035).

    The request middleware stores the client-supplied ``X-Request-ID`` as ``correlation_id`` and
    the derived/`traceparent` trace id as ``trace_id``. Audit rows persist both so an incident can
    be correlated from an audit event back to the request and trace ids echoed in the response
    headers. Background jobs/CLI writers (no request context) record ``None``.
    """
    ctx = get_request_context()
    if ctx is None:
        return {"request_id": None, "trace_id": None}
    return {"request_id": ctx.request_id or ctx.correlation_id, "trace_id": ctx.trace_id}
