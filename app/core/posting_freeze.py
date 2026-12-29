"""Phase 0 operator-controlled posting freeze ("kill switches").

Existing per-tenant feature flags are not a suitable Phase 0 safety control: they are tenant-scoped,
some gate whole route families including reads, and none of them stops the worker job handlers.
This module implements a process-wide, env-driven, explicit allow-list of **posting scopes** that
are frozen. It is deliberately narrow:

* default OFF: ``POSTING_FREEZE`` unset/empty means no behaviour change at all;
* reads (GET/HEAD/OPTIONS/TRACE) always pass;
* only the exact method + path pairs in ``_SCOPE_RULES`` are blocked, never a whole router family
  (except ``manufacturing.post``, which covers the work-order/build/WIP write family explicitly);
* the HTTP gate answers ``409`` with ``application/problem+json`` and code ``POSTING_FROZEN``;
* the four posting job handlers call :func:`guard_job_posting` before touching the database, so the
  worker fails the job (retries, then ``JobExecutionError``) instead of silently succeeding;
* an unknown scope name is a configuration error (:class:`PostingFreezeConfigError`) raised at app
  creation / guard time, never silently ignored (a typo must not silently leave posting open).

See ``inventory-data-model/phase0/KILL-SWITCHES.md`` for the operator runbook, the exact scope -> HTTP
command / job map, and the list of surfaces this control does **not** cover.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache

from app.core.config import Settings, get_settings

__all__ = [
    "ALL_POSTING_SCOPE",
    "JOB_SCOPES",
    "MUTATING_METHODS",
    "POSTING_SCOPES",
    "SAFE_METHODS",
    "PostingFreeze",
    "PostingFreezeConfigError",
    "PostingFrozenError",
    "get_posting_freeze",
    "guard_job_posting",
    "require_posting_scope_open",
]

#: HTTP methods that can never be frozen (measurement/read paths stay open during Phase 0).
SAFE_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
#: Non-safe methods considered by the HTTP gate.
MUTATING_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})

#: Umbrella token: expands to every scope in :data:`POSTING_SCOPES`. It is **not** a generic
#: "freeze every write in the app" switch, and it never blocks a read.
ALL_POSTING_SCOPE = "all_posting"

#: The explicit Phase 0 freeze scopes, in the order used for documentation.
POSTING_SCOPES: tuple[str, ...] = (
    "imports.post",
    "costing.revaluation.post",
    "costing.cogs_adjustment.post",
    "landed_cost.direct_post",
    "manufacturing.post",
    "wms.post",
    "quality.post",
    "distribution.post",
    "cost_version.activate",
)

#: Seeded job name -> freeze scope. The handlers call :func:`guard_job_posting` with these names.
JOB_SCOPES: Mapping[str, str] = {
    "ledger.import.process": "imports.post",
    "costing.standards.revalue": "costing.revaluation.post",
    "costing.cogs.true_up": "costing.cogs_adjustment.post",
    "costing.landedcost.allocate": "landed_cost.direct_post",
}


class PostingFreezeConfigError(ValueError):
    """Invalid ``POSTING_FREEZE`` configuration (unknown scope / unmapped job name)."""

    code = "POSTING_FREEZE_CONFIG_INVALID"


class PostingFrozenError(RuntimeError):
    """Raised by job guards when the job's posting scope is frozen.

    Not a ``*_DISABLED`` / ``DOMAIN_DISABLED`` error: the worker must mark the job **failed**, not
    ``skipped``. The worker retries per the job definition and then raises ``JobExecutionError``.
    """

    code = "POSTING_FROZEN"
    http_status = 409

    def __init__(self, scope: str, *, operation: str = "", configured_scopes: Iterable[str] = ()) -> None:
        self.scope = scope
        self.operation = operation
        self.configured_scopes = tuple(configured_scopes)
        detail = f"posting is frozen for scope {scope!r} by the operator POSTING_FREEZE switch"
        if operation:
            detail = f"{operation} blocked: {detail}"
        super().__init__(detail)


def _normalize_path(path: str) -> str:
    """Return a path-only form with trailing slashes removed so ``/post/`` cannot slip past."""
    normalized = (path or "").split("?", 1)[0]
    if not normalized.startswith("/"):
        normalized = "/" + normalized
    normalized = normalized.rstrip("/")
    return normalized or "/"


@dataclass(frozen=True, slots=True)
class _ScopeRule:
    """One frozen HTTP command family: exact method set + anchored path regex."""

    scope: str
    methods: frozenset[str]
    path_pattern: re.Pattern[str]


_MANUFACTURING_PREFIXES = (
    "work-orders",
    "work-order-operations",
    "work-order-components",
    "assembly-builds",
    "assembly-unbuilds",
    "wip-transactions",
)

# Every regex is anchored to the full path and only matches the posting/action endpoint itself.
# The canonical path's ``{id}`` parameter name is irrelevant; aliases with ``{id}`` (costing,
# quality) match the same ``[^/]+`` slot. The manufacturing scope intentionally blocks every
# POST/PATCH/PUT/DELETE under the work-order/build/WIP prefixes (draft edits, release, issue,
# complete, close, reverse, ...) because T-15..T-19 are spread across those commands; it still
# lets every GET through.
_SCOPE_RULES: tuple[_ScopeRule, ...] = (
    _ScopeRule(
        "imports.post",
        frozenset({"POST"}),
        re.compile(r"^/api/v1/imports/[^/]+/(?:post|retry)$"),
    ),
    _ScopeRule(
        "costing.revaluation.post",
        frozenset({"POST"}),
        re.compile(r"^/api/v1/cost-revaluations/[^/]+/(?:post|reverse)$"),
    ),
    _ScopeRule(
        "costing.cogs_adjustment.post",
        frozenset({"POST"}),
        re.compile(r"^/api/v1/cogs-adjustments/[^/]+/(?:post|reverse)$"),
    ),
    _ScopeRule(
        "landed_cost.direct_post",
        frozenset({"POST"}),
        re.compile(r"^/api/v1/landed-costs/[^/]+/(?:post|reverse)$"),
    ),
    _ScopeRule(
        "manufacturing.post",
        MUTATING_METHODS,
        re.compile(r"^/api/v1/(?:" + "|".join(_MANUFACTURING_PREFIXES) + r")(?:/|$)"),
    ),
    _ScopeRule(
        "wms.post",
        frozenset({"POST"}),
        re.compile(r"^/api/v1/(?:putaway-tasks|replenishment-tasks|status-change-tasks)/[^/]+/complete$"),
    ),
    _ScopeRule(
        "quality.post",
        frozenset({"POST"}),
        re.compile(r"^/api/v1/quality/inspections/[^/]+/(?:hold|release-hold)$"),
    ),
    _ScopeRule(
        "distribution.post",
        frozenset({"POST"}),
        re.compile(r"^/api/v1/inventory/distributions/[^/]+/(?:post|reverse)$"),
    ),
    _ScopeRule(
        "cost_version.activate",
        frozenset({"POST"}),
        re.compile(r"^/api/v1/cost-versions/[^/]+/activate$"),
    ),
)

_RULE_BY_SCOPE: Mapping[str, _ScopeRule] = {rule.scope: rule for rule in _SCOPE_RULES}


def _parse_tokens(raw: str | None) -> list[str]:
    """Split comma-separated env text, trim/case-fold, drop blanks and duplicates (order kept)."""
    tokens: list[str] = []
    for part in str(raw or "").split(","):
        token = part.strip().lower()
        if token and token not in tokens:
            tokens.append(token)
    return tokens


@dataclass(frozen=True, slots=True)
class PostingFreeze:
    """Parsed ``POSTING_FREEZE`` value: the expanded scope set plus the raw tokens configured."""

    scopes: frozenset[str] = frozenset()
    configured: tuple[str, ...] = ()

    @property
    def enabled(self) -> bool:
        return bool(self.scopes)

    @classmethod
    def parse(cls, raw: str | None) -> PostingFreeze:
        """Parse and validate ``POSTING_FREEZE``; raise on any unknown token (fail closed)."""
        tokens = _parse_tokens(raw)
        if not tokens:
            return cls()
        unknown = [token for token in tokens if token not in _RULE_BY_SCOPE and token != ALL_POSTING_SCOPE]
        if unknown:
            valid = ", ".join((*POSTING_SCOPES, ALL_POSTING_SCOPE))
            raise PostingFreezeConfigError(
                f"unknown POSTING_FREEZE scope(s): {', '.join(unknown)}; valid values: {valid}"
            )
        selected: set[str] = set()
        for token in tokens:
            if token == ALL_POSTING_SCOPE:
                selected.update(POSTING_SCOPES)
            else:
                selected.add(token)
        return cls(scopes=frozenset(selected), configured=tuple(tokens))

    def is_frozen(self, scope: str) -> bool:
        return scope in self.scopes

    def scope_for_request(self, method: str, path: str) -> str | None:
        """Return the frozen scope matching this HTTP command, or ``None`` when it must pass."""
        if not self.scopes:
            return None
        verb = (method or "").upper()
        if verb in SAFE_METHODS:
            return None
        normalized = _normalize_path(path)
        for rule in _SCOPE_RULES:
            if rule.scope in self.scopes and verb in rule.methods and rule.path_pattern.match(normalized):
                return rule.scope
        return None


@lru_cache(maxsize=16)
def _parse_cached(raw: str) -> PostingFreeze:
    return PostingFreeze.parse(raw)


def get_posting_freeze(settings: Settings | None = None) -> PostingFreeze:
    """Parse the current settings' ``POSTING_FREEZE`` (cached per raw setting value)."""
    current = settings if settings is not None else get_settings()
    return _parse_cached(str(current.posting_freeze or ""))


def require_posting_scope_open(scope: str, *, operation: str = "", freeze: PostingFreeze | None = None) -> None:
    """Raise :class:`PostingFrozenError` when ``scope`` is frozen; no-op otherwise.

    A caller passing a scope name that is not declared is a programming/configuration error; it raises
    :class:`PostingFreezeConfigError` rather than silently never matching.
    """
    if scope not in _RULE_BY_SCOPE:
        raise PostingFreezeConfigError(f"unknown posting freeze scope {scope!r}")
    active = freeze if freeze is not None else get_posting_freeze()
    if active.is_frozen(scope):
        raise PostingFrozenError(scope, operation=operation, configured_scopes=active.configured)


def guard_job_posting(job_name: str, *, freeze: PostingFreeze | None = None) -> None:
    """Job-entry guard: raise ``PostingFrozenError`` when this job's posting scope is frozen."""
    try:
        scope = JOB_SCOPES[job_name]
    except KeyError as exc:
        raise PostingFreezeConfigError(f"no posting freeze scope is mapped for job {job_name!r}") from exc
    require_posting_scope_open(scope, operation=f"job {job_name}", freeze=freeze)
