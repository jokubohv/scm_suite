"""Shared FastAPI dependencies: DB session, bearer/API-key authentication, capability scopes.

Full tenant/membership resolution is layered on top of these primitives by the FS-00 auth/rbac
services; this module stays DB-thin so routers compose it explicitly.
"""

from __future__ import annotations

import hmac
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Annotated, Any, cast
from uuid import UUID

from fastapi import Depends, Header, HTTPException, Request
from pydantic_core import PydanticUndefined
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.repositories.api_keys import derive_api_key_pepper
from app.core.security.errors import SecurityError, TokenInvalid
from app.core.security.scopes import EffectivePermissions, ScopeRegistry
from app.core.security.tokens import (
    AccessTokenClaims,
    ApiKeyHasher,
    HmacTokenSigner,
    TokenConfig,
    TokenService,
)
from app.db.session import session_scope


@dataclass(frozen=True, slots=True)
class Principal:
    """Authenticated platform principal derived from a validated access token."""

    identity_id: str
    app_user_id: str
    tenant_id: str
    token_version: int
    scopes: frozenset[str]

    def permissions(self) -> EffectivePermissions:
        return EffectivePermissions(scopes=self.scopes)


@dataclass(frozen=True, slots=True)
class AuthContext:
    """Resolved authentication context for either a JWT or a tenant API key."""

    kind: str
    identity_id: str
    app_user_id: str
    tenant_id: str
    token_version: int
    scopes: frozenset[str]


@lru_cache(maxsize=1)
def _settings() -> Settings:
    return get_settings()


@lru_cache(maxsize=1)
def token_service() -> TokenService:
    settings = _settings()
    return TokenService(
        HmacTokenSigner(settings.jwt_secret),
        config=TokenConfig(
            issuer=settings.jwt_issuer,
            audience=settings.jwt_audience,
            access_ttl_seconds=settings.access_token_ttl_seconds,
            refresh_ttl_seconds=settings.refresh_token_ttl_seconds,
        ),
    )


@lru_cache(maxsize=1)
def scope_registry() -> ScopeRegistry:
    return ScopeRegistry()


async def get_db() -> AsyncIterator[AsyncSession]:
    async with session_scope() as session:
        yield session


def _super_admin_value() -> str:
    """The configured bootstrap token, or empty when bootstrap is disabled."""
    value = get_settings().super_admin_token or ""
    return value.strip()


def _require_super_admin_token(supplied: str | None) -> None:
    expected = _super_admin_value()
    if not expected or len(expected) < 24:
        raise HTTPException(
            status_code=503,
            detail={"code": "BOOTSTRAP_DISABLED", "message": "super-admin bootstrap is not configured", "details": {}},
        )
    if not supplied or not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(
            status_code=401,
            detail={"code": "SUPER_ADMIN_TOKEN_INVALID", "message": "valid super-admin token required", "details": {}},
        )


async def require_super_admin(
    x_super_admin_token: Annotated[str | None, Header(alias="X-Super-Admin-Token")] = None,
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    """FastAPI guard for operator-only bootstrap endpoints."""
    supplied = x_super_admin_token
    if not supplied and authorization and authorization.lower().startswith("bearer "):
        supplied = authorization.split(" ", 1)[1].strip()
    _require_super_admin_token(supplied)


async def require_account_creation_authority(
    x_super_admin_token: Annotated[str | None, Header(alias="X-Super-Admin-Token")] = None,
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    """Gate ordinary account/tenant-creation routes in hardened deployments."""
    if not get_settings().account_creation_super_admin_only:
        return
    supplied = x_super_admin_token
    if not supplied and authorization and authorization.lower().startswith("bearer "):
        supplied = authorization.split(" ", 1)[1].strip()
    _require_super_admin_token(supplied)


_PUBLIC_AUTH_PATHS = frozenset({
    "/api/v1/auth/login",
    "/api/v1/auth/select-tenant",
    "/api/v1/auth/providers",
    "/api/v1/auth/refresh",
    "/api/v1/auth/logout",
    "/api/v1/auth/sso/start",
    "/api/v1/auth/sso/callback",
})


def _is_public_auth_path(path: str) -> bool:
    return path in _PUBLIC_AUTH_PATHS or (
        path.startswith("/api/v1/admin/invitations/") and path.endswith("/accept")
    )


async def authenticate_api_key(raw_key: str) -> AuthContext | None:
    """Resolve an X-API-Key to a tenant-scoped principal.

    API keys are indexed by their non-secret prefix. Lookup runs in a separate privileged session
    because the key must be resolved before a tenant GUC exists; the request's own session is then
    opened with the resolved tenant and normal RLS applies to the handler.
    """
    settings = _settings()
    hasher = ApiKeyHasher(derive_api_key_pepper(settings.jwt_secret))
    try:
        prefix = hasher.split_prefix(raw_key)
    except Exception:  # noqa: BLE001 - malformed credentials are a 401, not a 500
        return None
    rows: list[dict[str, object]] = []
    async with session_scope() as lookup_db:
        can_switch = await lookup_db.scalar(
            text(
                "SELECT 1 FROM pg_roles r WHERE r.rolname = 'platform_auth' "
                "AND has_table_privilege(r.oid, 'platform.api_key', 'SELECT')"
            )
        )
        if can_switch:
            await lookup_db.execute(text("SET LOCAL ROLE platform_auth"))
        try:
            result = await lookup_db.execute(
                text(
                    "SELECT k.id, k.tenant_id, k.secret_hash, k.scopes, k.revoked_at, k.expires_at, "
                    "       k.created_by, u.identity_id, t.status AS tenant_status "
                    "FROM platform.api_key k "
                    "JOIN platform.tenant t ON t.id = k.tenant_id "
                    "LEFT JOIN platform.app_user u ON u.tenant_id = k.tenant_id AND u.id = k.created_by "
                    "WHERE k.key_prefix = :prefix"
                ),
                {"prefix": prefix},
            )
            rows = [dict(row) for row in result.mappings().all()]
        finally:
            if can_switch:
                await lookup_db.execute(text("RESET ROLE"))
    now = datetime.now(UTC)
    for row in rows:
        if not hasher.verify(raw_key, str(row["secret_hash"])):
            continue
        if row.get("revoked_at") is not None:
            return None
        expires_at = row.get("expires_at")
        if expires_at is not None:
            if not isinstance(expires_at, datetime):
                return None
            expired_at = expires_at if expires_at.tzinfo else expires_at.replace(tzinfo=UTC)
            if expired_at <= now:
                return None
        if str(row.get("tenant_status") or "") != "ACTIVE":
            return None
        tenant_id = str(row["tenant_id"])
        created_by = row.get("created_by")
        key_id = str(row["id"])
        app_user_id = str(created_by or key_id)
        identity_id = str(row.get("identity_id") or created_by or key_id)
        return AuthContext(
            kind="api_key",
            identity_id=identity_id,
            app_user_id=app_user_id,
            tenant_id=tenant_id,
            token_version=0,
            scopes=frozenset(str(scope) for scope in cast("Iterable[Any]", row.get("scopes") or [])),
        )
    return None


async def get_request_auth(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> AuthContext | None:
    """Resolve bearer JWT or X-API-Key without requiring a tenant context yet."""
    del db
    path = request.url.path
    if path.startswith("/api/v1/bootstrap") or _is_public_auth_path(path):
        return None
    api_key = request.headers.get("x-api-key")
    if api_key:
        # Machine credentials are for business integrations, never for identity/session
        # self-service endpoints (login/refresh/switch-tenant/me). Those require a JWT.
        if path.startswith("/api/v1/auth/") or path == "/api/v1/me" or path.startswith("/api/v1/me/"):
            return None
        return await authenticate_api_key(api_key)
    authorization = request.headers.get("authorization", "")
    if authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
        if token:
            try:
                claims = token_service().decode_access_token(token)
            except SecurityError:
                return None
            return AuthContext(
                kind="bearer",
                identity_id=claims.sub,
                app_user_id=claims.uid,
                tenant_id=claims.tid,
                token_version=claims.tv,
                scopes=frozenset(claims.scopes),
            )
    return None


async def require_api_key_auth(
    auth: Annotated[AuthContext | None, Depends(get_request_auth)],
) -> AuthContext:
    """Require a tenant API key specifically (JWT bearer tokens are not accepted)."""
    if auth is None or auth.kind != "api_key":
        raise TokenInvalid("API key required")
    return auth


async def get_request_db(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    auth: Annotated[AuthContext | None, Depends(get_request_auth)],
) -> AsyncSession:
    """Request DB session with tenant RLS context / auth-role routing.

    * Authenticated requests set ``app.tenant_id`` from the verified access-token claim in the same
      transaction as the handler (``SET LOCAL``), so RLS policies apply to the app login.
    * Public authentication endpoints run as the ``platform_auth`` service role (BYPASSRLS) because
      login must discover identities/memberships before a tenant context exists. The role is optional
      in dev (superuser test DB); in production provision-db-roles.sh creates it.
    """
    path = request.url.path
    auth_path = path.startswith("/api/v1/auth") or (
        path.startswith("/api/v1/admin/invitations/") and path.endswith("/accept")
    )
    if path.startswith("/api/v1/bootstrap"):
        # Pre-tenant operator endpoints have no tenant claim. Give RLS a safe SYSTEM context so
        # lookups before the new tenant id exists do not evaluate an empty setting.
        await db.execute(
            text("SELECT set_config('app.tenant_id', :tenant_id, true)"),
            {"tenant_id": "00000000-0000-0000-0000-000000000000"},
        )
    elif auth_path:
        # Switch to the auth service role only where it is actually provisioned/granted (production
        # DB). The role is cluster-wide, while the dev/test database intentionally runs as superuser
        # without platform_auth grants; switching there would break tests and is unnecessary.
        can_switch = await db.scalar(
            text(
                "SELECT 1 FROM pg_roles r WHERE r.rolname = 'platform_auth' "
                "AND has_table_privilege(r.oid, 'platform.user_identity', 'SELECT')"
            )
        )
        if can_switch:
            await db.execute(text("SET LOCAL ROLE platform_auth"))
    elif auth is not None:
        await db.execute(
            text("SELECT set_config('app.tenant_id', :tenant_id, true)"),
            {"tenant_id": auth.tenant_id},
        )
    return db


async def get_bearer_token(authorization: Annotated[str | None, Header()] = None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise TokenInvalid("bearer token required")
    token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise TokenInvalid("bearer token required")
    return token


async def get_access_claims(
    token: Annotated[str, Depends(get_bearer_token)],
) -> AccessTokenClaims:
    return token_service().decode_access_token(token)


async def get_current_principal(
    auth: Annotated[AuthContext | None, Depends(get_request_auth)],
) -> Principal:
    if auth is None:
        raise TokenInvalid("bearer token or API key required")
    return Principal(
        identity_id=auth.identity_id,
        app_user_id=auth.app_user_id,
        tenant_id=auth.tenant_id,
        token_version=auth.token_version,
        scopes=auth.scopes,
    )


def require_scope(scope: str):
    """Dependency factory: require one capability scope (deny-by-default)."""

    async def _dependency(
        principal: Annotated[Principal, Depends(get_current_principal)],
    ) -> Principal:
        scope_registry().require_scope(principal.permissions(), scope)
        return principal

    return _dependency


SettingsDep = Annotated[Settings, Depends(_settings)]
_ACTION_BODY_OPTIONAL_TAILS = frozenset({
    "submit", "post", "approve", "reject", "release", "start", "complete", "cancel", "void",
    "reverse", "match", "assign", "activate", "inactivate", "close", "pause", "resume", "apply",
    "rotate", "rotate-secret", "revoke", "resend", "accept", "deactivate", "reactivate", "issue",
    "backflush", "unbuild", "build", "refresh", "archive", "clone", "merge", "suspend", "offboard",
    "logout", "select-tenant", "test", "evaluate", "generate", "recalculate", "reset", "confirm",
    "arrive", "depart", "receive", "dispatch", "deliver", "load", "unload", "pack", "ship", "pick",
    "putaway", "manifest", "collect", "move", "recount", "count", "transfer",
    # BUG-033: documented optional/{} action bodies (OpenAPI body optional or default {}):
    # shipment ready, device-session heartbeat/end, special-order fulfil. ``reset-counter`` stays
    # *required* (its OpenAPI body marks qty required), so it is intentionally not listed here.
    "ready", "heartbeat", "end", "fulfil",
})


_MISSING = object()


def _body_field_allows_empty_object(body_field: Any) -> bool:
    """Return whether the matched route's body schema accepts an empty JSON object ``{}``.

    FastAPI 0.138 (Pydantic v2) exposes ``APIRoute.body_field`` as a ``ModelField | None`` without a
    ``required`` flag: a body-less route has ``body_field is None``; a required body has
    ``default is PydanticUndefined``; an optional body (``Body(default=None)``, ``Model | None = None``
    or a default model instance) carries a defined default. This mirrors OpenAPI ``requestBody``
    absent/optional semantics. Unknown metadata shapes return ``False`` (keep rejecting ``{}``;
    fail-safe) while callers keep the tail allow-list fallback for requests without route metadata.
    """
    if body_field is None:
        return True
    required = getattr(body_field, "required", None)
    if isinstance(required, bool):
        return not required
    default = getattr(body_field, "default", _MISSING)
    if default is _MISSING:
        field_info = getattr(body_field, "field_info", None)
        default = getattr(field_info, "default", _MISSING)
    if default is _MISSING:
        return False
    return default is not PydanticUndefined


@dataclass(frozen=True, slots=True)
class _GuardCredential:
    """Outcome of guard-level credential resolution (ordering hardening; never admits a request)."""

    valid: bool
    scopes: frozenset[str] = frozenset()
    kind: str = ""
    identity_id: str = ""
    tenant_id: str = ""


def _route_dependency_names(route: Any) -> frozenset[str]:
    """Return the callable names in the matched route's FastAPI dependency graph.

    Used only to detect special authentication dependencies (``require_api_key_auth`` /
    ``require_account_creation_authority``) that the app-level empty-body guard must respect before
    rejecting. Missing/exotic metadata yields an empty set (the guard keeps its legacy decision).
    """
    dependant = getattr(route, "dependant", None)
    if dependant is None:
        return frozenset()
    names: set[str] = set()
    stack: list[Any] = [dependant]
    seen: set[int] = set()
    while stack:
        dependency = stack.pop()
        if dependency is None or id(dependency) in seen:
            continue
        seen.add(id(dependency))
        call = getattr(dependency, "call", None)
        if call is not None:
            names.add(getattr(call, "__name__", ""))
        stack.extend(getattr(dependency, "dependencies", ()) or ())
    return frozenset(names)


def _required_capability_scopes(route: Any) -> frozenset[str]:
    """Collect capability scopes declared by ``require_scope(...)`` dependencies on a route.

    ``require_scope(scope)`` returns a closure named ``_dependency`` with ``scope`` as a free
    variable; walking the route dependant mirrors what FastAPI enforces after this app-level
    dependency runs. Missing/unrecognised metadata yields an empty set: the guard then keeps its
    legacy reject decision and never turns an uninspectable scope into an allow.
    """
    dependant = getattr(route, "dependant", None)
    if dependant is None:
        return frozenset()
    scopes: set[str] = set()
    stack: list[Any] = [dependant]
    seen: set[int] = set()
    while stack:
        dependency = stack.pop()
        if dependency is None or id(dependency) in seen:
            continue
        seen.add(id(dependency))
        call = getattr(dependency, "call", None)
        if (
            call is not None
            and getattr(call, "__name__", "") == "_dependency"
            and "require_scope" in getattr(call, "__qualname__", "")
        ):
            code = getattr(call, "__code__", None)
            for name, cell in zip(
                getattr(code, "co_freevars", ()),
                getattr(call, "__closure__", None) or (),
                strict=False,
            ):
                if name != "scope":
                    continue
                try:
                    required = cell.cell_contents
                except ValueError:
                    continue
                if isinstance(required, str):
                    scopes.add(required)
        stack.extend(getattr(dependency, "dependencies", ()) or ())
    return frozenset(scopes)


def _guard_super_admin_supplied(request: Request) -> str | None:
    supplied = request.headers.get("x-super-admin-token")
    if supplied:
        return supplied
    authorization = request.headers.get("authorization", "")
    if authorization.lower().startswith("bearer "):
        return authorization.split(" ", 1)[1].strip()
    return None


async def _guard_is_platform_admin(identity_id: str) -> bool:
    """Resolve the global ``is_platform_admin`` flag for ``_platform_admin_principal`` ordering.

    Mirrors the DB check that route dependency performs after authentication. Used only when the
    guard would otherwise reject a required-body ``{}`` request on the two platform-tenant write
    routes; a lookup failure is handled by the caller (deferred to route auth, never admitted).
    """
    from app.core.repositories.platform_admin import PlatformAdminRepository

    async with session_scope() as lookup_db:
        return await PlatformAdminRepository(lookup_db).is_platform_admin(identity_id)


async def _guard_credential(request: Request) -> _GuardCredential:
    """Resolve request credentials the way ``get_request_auth`` will, for ordering only.

    The empty-body guard is an app-level dependency and therefore runs before route-level
    authentication/authorisation dependencies. When it would reject an empty ``{}`` body it first
    checks whether the supplied credential is valid for the matched route: if not, it defers to the
    route's own dependencies so callers receive the baseline 401 (or bootstrap 503) instead of a
    validation 422 masking it. A deferred request is never admitted by this guard; route
    authentication/authorisation still runs and rejects before the handler.
    """
    path = request.url.path
    if path.startswith("/api/v1/bootstrap"):
        try:
            _require_super_admin_token(_guard_super_admin_supplied(request))
        except HTTPException:
            return _GuardCredential(valid=False, kind="super_admin")
        return _GuardCredential(valid=True, kind="super_admin")
    if _is_public_auth_path(path):
        # Public auth routes perform no token authentication; keep the legacy guard decision.
        return _GuardCredential(valid=True, kind="public")
    api_key = request.headers.get("x-api-key")
    if api_key:
        # Mirrors get_request_auth: machine credentials are rejected on identity/session routes.
        if path.startswith("/api/v1/auth/") or path == "/api/v1/me" or path.startswith("/api/v1/me/"):
            return _GuardCredential(valid=False, kind="api_key")
        try:
            auth = await authenticate_api_key(api_key)
        except Exception:  # noqa: BLE001 - never mask auth infrastructure failures as guard 422s
            return _GuardCredential(valid=False, kind="api_key")
        if auth is None:
            return _GuardCredential(valid=False, kind="api_key")
        return _GuardCredential(
            valid=True,
            scopes=frozenset(auth.scopes),
            kind="api_key",
            identity_id=auth.identity_id,
            tenant_id=auth.tenant_id,
        )
    authorization = request.headers.get("authorization", "")
    if authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
        if not token:
            return _GuardCredential(valid=False, kind="bearer")
        try:
            claims = token_service().decode_access_token(token)
        except SecurityError:
            return _GuardCredential(valid=False, kind="bearer")
        return _GuardCredential(
            valid=True,
            scopes=frozenset(claims.scopes),
            kind="bearer",
            identity_id=claims.sub,
            tenant_id=claims.tid,
        )
    # Only an X-Super-Admin-Token (or non-bearer Authorization) on a tenant route: route auth rejects.
    return _GuardCredential(valid=False, kind="")


async def _guard_ordering_defers(request: Request) -> bool:
    """Return whether credential/scope failure must be reported by route auth (401/403) first."""
    credential = await _guard_credential(request)
    if not credential.valid:
        return True
    route = request.scope.get("route")
    dependency_names = _route_dependency_names(route)
    if "require_api_key_auth" in dependency_names and credential.kind != "api_key":
        return True
    if (
        "require_account_creation_authority" in dependency_names
        and _settings().account_creation_super_admin_only
    ):
        try:
            _require_super_admin_token(_guard_super_admin_supplied(request))
        except HTTPException:
            return True
    required_scopes = _required_capability_scopes(route)
    if required_scopes:
        permissions = EffectivePermissions(scopes=credential.scopes)
        registry = scope_registry()
        for required_scope in required_scopes:
            try:
                registry.require_scope(permissions, required_scope)
            except Exception:  # noqa: BLE001 - route dependency re-runs and reports the exact 403
                return True
    if "_platform_admin_principal" in dependency_names:
        # R1 (T95 review): ``_platform_admin_principal`` is a route-level custom authorization
        # dependency (SYSTEM tenant claim + global ``is_platform_admin`` flag), not a
        # ``require_scope``. Mirror it so valid credentials failing only that check get route auth's
        # 403 FORBIDDEN_PLATFORM_ADMIN instead of the guard's 422. The request is still rejected by
        # route auth: this guard never admits it.
        from app.core.security.tenant_context import SYSTEM_TENANT_ID_TEXT

        if str(credential.tenant_id) != SYSTEM_TENANT_ID_TEXT:
            return True
        try:
            is_platform_admin = await _guard_is_platform_admin(credential.identity_id)
        except Exception:  # noqa: BLE001 - never mask auth/DB failures as guard 422s
            return True
        if not is_platform_admin:
            return True
    return False


async def reject_empty_create_body(request: Request) -> None:
    """Return 422 for an authenticated create-style JSON request with an empty object body.

    Many module routers intentionally accept a free-form ``dict`` payload and validate it in the
    service layer. Empty objects reached those services and raised ``KeyError``/DB NOT NULL errors
    (500). Action endpoints (submit/post/approve/...) legitimately accept an empty body; create
    endpoints require the caller to supply the payload.

    BUG-047: the guard is route/schema-aware. When the matched FastAPI route is available in
    ``request.scope``, endpoints with no request body or an optional/default body skip the guard
    (matching their OpenAPI ``requestBody`` optionality), while required-body endpoints — including
    free-form ``dict`` creates — still reject ``{}``. When route metadata is unavailable (direct
    unit calls, custom routes), the legacy final-path-segment allow-list remains the fallback and
    everything else keeps rejecting ``{}``.
    """
    if request.method not in {"POST", "PUT", "PATCH"}:
        return
    if (
        not request.headers.get("authorization")
        and not request.headers.get("x-api-key")
        and not request.headers.get("x-super-admin-token")
    ):
        return
    path = request.url.path.rstrip("/")
    tail = path.rsplit("/", 1)[-1]
    if tail in _ACTION_BODY_OPTIONAL_TAILS:
        return
    route = request.scope.get("route")
    if route is not None and hasattr(route, "body_field"):
        if _body_field_allows_empty_object(route.body_field):
            return
    content_type = request.headers.get("content-type", "")
    if "json" not in content_type:
        return
    raw = await request.body()
    if not raw.strip():
        return
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return
    if parsed == {}:
        # Ordering hardening (T95): app-level dependencies run before route-level authentication
        # and capability-scope dependencies. If this request would fail those checks, defer to them
        # so the caller sees the baseline 401/403 instead of masking it with this guard's 422. The
        # request is never admitted: route authentication/authorisation still runs and rejects
        # before the endpoint handler. Valid, authorised callers still get this guard's 422
        # (BUG-047 body semantics unchanged).
        if await _guard_ordering_defers(request):
            return
        raise HTTPException(status_code=422, detail="request body must contain the required fields")


def parse_uuid_param(value: Any, *, field: str, location: str) -> UUID:
    """Parse a UUID path/query parameter or raise the standard 422 problem response (BUG-048).

    Only parameters explicitly routed through this helper are parsed; arbitrary ``ValueError``s are
    deliberately not mapped globally (they can mask real defects). Malformed values yield 422
    ``VALIDATION_FAILED`` with the offending field/location in ``details`` instead of a Python
    ``ValueError`` escaping to the generic 500 handler.
    """
    try:
        return UUID(str(value))
    except (AttributeError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "VALIDATION_FAILED",
                "message": f"{location} parameter '{field}' must be a UUID",
                "details": [{"field": field, "location": location, "kind": "invalid_uuid"}],
            },
        ) from exc


def _is_uuid_path_param(name: str) -> bool:
    """All ``id`` / ``*_id`` path parameters in the routers using this dependency are UUIDs."""
    return name == "id" or name.endswith("_id")


def _query_param_is_required(route: Any, name: str) -> bool:
    """Return whether the matched route declares query parameter ``name`` as required.

    FastAPI 0.138 exposes query params on ``route.dependant.query_params`` as ``ModelField``
    objects whose ``default`` is ``PydanticUndefined`` for required params and ``None`` (or another
    default) for optional ones.
    """
    dependant = getattr(route, "dependant", None)
    for field in getattr(dependant, "query_params", None) or ():
        if getattr(field, "name", None) != name:
            continue
        required = getattr(field, "required", None)
        if isinstance(required, bool):
            return required
        default = getattr(field, "default", _MISSING)
        if default is _MISSING:
            field_info = getattr(field, "field_info", None)
            default = getattr(field_info, "default", _MISSING)
        if default is _MISSING:
            return False
        return default is PydanticUndefined
    return False


def validate_uuid_request_params(request: Request, *, query_names: Iterable[str] = ()) -> None:
    """Validate UUID-shaped path and query parameters on a request (BUG-048).

    * Every matched path parameter named ``id`` or ending in ``_id`` is validated as a UUID. The
      affected routers expose only UUID identifiers under those names (their only non-id path
      parameters are ``code`` and ``external_customer_ref``, which are left untouched).
    * ``query_names`` lists the router's UUID query filters. Every repeated value is validated. An
      empty-string value is rejected (422) only when the matched route declares that query parameter
      as **required** (e.g. ``/atp?item_id=``); an empty optional filter (e.g. ``/items?category_id=``)
      is skipped so existing list/ignore-empty semantics stay 200.
    * Valid values are passed through untouched as strings so existing handlers/services keep
      working; malformed values fail fast with 422 ``VALIDATION_FAILED`` before the endpoint body,
      preserving valid-existing 200 / valid-unknown 404 / hyphenless-UUID 404 controls.
    """
    names = tuple(dict.fromkeys(query_names))
    for name, value in request.path_params.items():
        if _is_uuid_path_param(name) and value is not None and value != "":
            parse_uuid_param(value, field=name, location="path")
    if not names:
        return
    route = request.scope.get("route")
    for name in names:
        required = _query_param_is_required(route, name)
        for value in request.query_params.getlist(name):
            if value is None:
                continue
            if value == "" and not required:
                continue
            parse_uuid_param(value, field=name, location="query")


def validate_uuid_params(*, query_names: Iterable[str] = ()) -> Callable[[Request], Awaitable[None]]:
    """Build a FastAPI dependency wrapper around :func:`validate_uuid_request_params`.

    Routers use the ordering-safe endpoint wrapper in :mod:`app.api.routing` (which runs after
    authentication and capability-scope dependencies) rather than attaching this dependency at the
    router level; this factory remains for direct use/tests and dependency composition.
    """
    names = tuple(dict.fromkeys(query_names))

    async def _dependency(request: Request) -> None:
        validate_uuid_request_params(request, query_names=names)

    return _dependency


DbDep = Annotated[AsyncSession, Depends(get_request_db)]
PrincipalDep = Annotated[Principal, Depends(get_current_principal)]
ApiKeyAuthDep = Annotated[AuthContext, Depends(require_api_key_auth)]
