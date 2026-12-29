"""Phase 0 posting freeze: scope parsing/validation, method+path matching and job guards.

Pure/no-DB. HTTP enforcement via ``TestClient(create_app())`` lives in
``test_posting_freeze_http.py``; worker failure integration is in ``test_posting_freeze_jobs.py``.
"""

from __future__ import annotations

import pytest

from app.core.posting_freeze import (
    ALL_POSTING_SCOPE,
    JOB_SCOPES,
    POSTING_SCOPES,
    PostingFreeze,
    PostingFreezeConfigError,
    PostingFrozenError,
    guard_job_posting,
    require_posting_scope_open,
)

# Every HTTP command each explicit scope must block (verified against deployment/runtime.openapi.json,
# including the alias paths that reuse ``{id}`` instead of the canonical parameter name).
FROZEN_COMMANDS: dict[str, tuple[tuple[str, str], ...]] = {
    "imports.post": (
        ("POST", "/api/v1/imports/imp-1/post"),
        ("POST", "/api/v1/imports/imp-1/retry"),
    ),
    "costing.revaluation.post": (
        ("POST", "/api/v1/cost-revaluations/rev-1/post"),
        ("POST", "/api/v1/cost-revaluations/rev-1/reverse"),
    ),
    "costing.cogs_adjustment.post": (
        ("POST", "/api/v1/cogs-adjustments/cogs-1/post"),
        ("POST", "/api/v1/cogs-adjustments/cogs-1/reverse"),
    ),
    "landed_cost.direct_post": (
        ("POST", "/api/v1/landed-costs/lc-1/post"),
        ("POST", "/api/v1/landed-costs/lc-1/reverse"),
    ),
    "manufacturing.post": (
        ("POST", "/api/v1/work-orders"),
        ("POST", "/api/v1/work-orders/wo-1/release"),
        ("POST", "/api/v1/work-orders/wo-1/issue"),
        ("POST", "/api/v1/work-orders/wo-1/complete"),
        ("POST", "/api/v1/work-orders/wo-1/close"),
        ("POST", "/api/v1/work-orders/wo-1/void"),
        ("PATCH", "/api/v1/work-orders/wo-1"),
        ("POST", "/api/v1/work-orders/mass-create"),
        ("POST", "/api/v1/work-order-operations/op-1/complete"),
        ("PATCH", "/api/v1/work-order-operations/op-1"),
        ("PATCH", "/api/v1/work-order-components/comp-1"),
        ("POST", "/api/v1/assembly-builds"),
        ("POST", "/api/v1/assembly-builds/build-1/post"),
        ("POST", "/api/v1/assembly-builds/build-1/reverse"),
        ("POST", "/api/v1/assembly-builds/build-1/unbuild"),
        ("POST", "/api/v1/assembly-unbuilds"),
        ("POST", "/api/v1/assembly-unbuilds/unbuild-1/post"),
        ("POST", "/api/v1/assembly-unbuilds/unbuild-1/reverse"),
        ("POST", "/api/v1/wip-transactions"),
        ("POST", "/api/v1/wip-transactions/wip-1/post"),
        ("POST", "/api/v1/wip-transactions/wip-1/reverse"),
    ),
    "wms.post": (
        ("POST", "/api/v1/putaway-tasks/task-1/complete"),
        ("POST", "/api/v1/replenishment-tasks/task-1/complete"),
        ("POST", "/api/v1/status-change-tasks/task-1/complete"),
    ),
    "quality.post": (
        ("POST", "/api/v1/quality/inspections/insp-1/hold"),
        ("POST", "/api/v1/quality/inspections/insp-1/release-hold"),
    ),
    "distribution.post": (
        ("POST", "/api/v1/inventory/distributions/dist-1/post"),
        ("POST", "/api/v1/inventory/distributions/dist-1/reverse"),
    ),
    "cost_version.activate": (("POST", "/api/v1/cost-versions/ver-1/activate"),),
}

# Commands that must NOT be frozen, even with ``all_posting`` configured: reads, pre-posting
# transitions, unrelated writes, other posting families, and near-miss path prefixes.
NOT_FROZEN_COMMANDS: tuple[tuple[str, str], ...] = (
    # Reads on otherwise-frozen resource families (GET/HEAD/OPTIONS always pass).
    ("GET", "/api/v1/imports/imp-1"),
    ("GET", "/api/v1/imports/imp-1/post"),
    ("GET", "/api/v1/imports/imp-1/rows"),
    ("HEAD", "/api/v1/imports/imp-1/post"),
    ("OPTIONS", "/api/v1/cost-revaluations/rev-1/post"),
    ("GET", "/api/v1/cost-revaluations/rev-1"),
    ("GET", "/api/v1/landed-costs/lc-1/allocations"),
    ("GET", "/api/v1/work-orders/wo-1"),
    ("GET", "/api/v1/work-orders/wo-1/wip-balance"),
    ("GET", "/api/v1/wip-transactions/wip-1"),
    ("GET", "/api/v1/putaway-tasks/task-1"),
    ("GET", "/api/v1/quality/inspections/insp-1"),
    ("GET", "/api/v1/cost-versions/ver-1"),
    ("GET", "/healthz"),
    # Pre-posting lifecycle transitions / draft creation / validation.
    ("POST", "/api/v1/imports"),
    ("POST", "/api/v1/imports/imp-1/validate"),
    ("POST", "/api/v1/cost-revaluations"),
    ("POST", "/api/v1/cost-revaluations/rev-1/submit"),
    ("POST", "/api/v1/cost-revaluations/rev-1/approve"),
    ("POST", "/api/v1/cogs-adjustments"),
    ("POST", "/api/v1/cogs-adjustments/cogs-1/submit"),
    ("POST", "/api/v1/cogs-adjustments/cogs-1/approve"),
    ("POST", "/api/v1/landed-costs"),
    ("POST", "/api/v1/landed-costs/lc-1/submit"),
    ("POST", "/api/v1/landed-costs/lc-1/approve"),
    ("POST", "/api/v1/landed-costs/lc-1/allocations/approve"),
    ("POST", "/api/v1/landed-costs/lc-1/void"),
    ("POST", "/api/v1/cost-versions"),
    ("POST", "/api/v1/cost-versions/ver-1/approve"),
    ("POST", "/api/v1/cost-versions/ver-1/planned-standards"),
    ("POST", "/api/v1/standard-costs"),
    ("POST", "/api/v1/putaway-tasks/generate"),
    ("POST", "/api/v1/putaway-tasks/task-1/start"),
    ("POST", "/api/v1/putaway-tasks/task-1/assign"),
    ("POST", "/api/v1/putaway-tasks/task-1/cancel"),
    ("POST", "/api/v1/status-change-tasks"),
    ("POST", "/api/v1/quality/inspections"),
    ("POST", "/api/v1/quality/inspections/insp-1/start"),
    ("POST", "/api/v1/quality/inspections/insp-1/results"),
    ("POST", "/api/v1/quality/inspections/insp-1/complete"),
    ("POST", "/api/v1/quality/inspections/insp-1/waive"),
    ("POST", "/api/v1/quality/inspections/insp-1/cancel"),
    ("POST", "/api/v1/inventory/distributions"),
    ("POST", "/api/v1/inventory/distributions/dist-1/approve"),
    # Unrelated commands (other posting families and master data).
    ("POST", "/api/v1/items"),
    ("POST", "/api/v1/adjustments"),
    ("POST", "/api/v1/item-receipts/receipt-1/post"),
    ("POST", "/api/v1/vendor-bills/bill-1/post"),
    ("POST", "/api/v1/vendor-credits/credit-1/post"),
    ("PATCH", "/api/v1/assemblies/asm-1"),
    ("POST", "/api/v1/assemblies/asm-1/explode"),
    ("DELETE", "/api/v1/location-costing-groups/grp-1/members/loc-1"),
    # Near-miss prefixes/suffixes that must never match by substring.
    ("POST", "/api/v1/imports-archive/imp-1/post"),
    ("POST", "/api/v1/imports/imp-1/post/extra"),
    ("POST", "/api/v1/imports/imp-1/postpone"),
    ("POST", "/api/v1/work-orders-archive/wo-1/release"),
    ("POST", "/api/v1/work-ordersX/wo-1/release"),
    ("POST", "/api/v1/landed-costs-archive/lc-1/post"),
    ("POST", "/api/v1/cost-versions-archive/ver-1/activate"),
    ("POST", "/api/v1/notifications/imports/imp-1/post"),
)

# Every explicit scope has exactly the commands declared above.
assert set(FROZEN_COMMANDS) == set(POSTING_SCOPES)


# --------------------------------------------------------------------------- parsing / validation
@pytest.mark.parametrize("raw", [None, "", "   ", " , , "])
def test_empty_setting_is_off(raw: str | None) -> None:
    freeze = PostingFreeze.parse(raw)
    assert freeze.enabled is False
    assert freeze.scopes == frozenset()
    assert freeze.configured == ()
    for commands in FROZEN_COMMANDS.values():
        for method, path in commands:
            assert freeze.scope_for_request(method, path) is None


def test_explicit_scopes_parse_and_stay_isolated() -> None:
    freeze = PostingFreeze.parse("imports.post, wms.post")
    assert freeze.enabled is True
    assert freeze.scopes == frozenset({"imports.post", "wms.post"})
    assert freeze.configured == ("imports.post", "wms.post")
    assert freeze.is_frozen("imports.post")
    assert not freeze.is_frozen("quality.post")
    assert freeze.scope_for_request("POST", "/api/v1/imports/imp-1/post") == "imports.post"
    assert freeze.scope_for_request("POST", "/api/v1/putaway-tasks/task-1/complete") == "wms.post"
    assert freeze.scope_for_request("POST", "/api/v1/quality/inspections/insp-1/hold") is None


def test_scope_tokens_are_case_insensitive_and_deduplicated() -> None:
    freeze = PostingFreeze.parse(" Imports.Post , IMPORTS.POST , WMS.post , ")
    assert freeze.scopes == frozenset({"imports.post", "wms.post"})
    assert freeze.configured == ("imports.post", "wms.post")


def test_all_posting_expands_to_every_explicit_scope() -> None:
    freeze = PostingFreeze.parse(ALL_POSTING_SCOPE)
    assert freeze.enabled is True
    assert freeze.scopes == frozenset(POSTING_SCOPES)
    assert freeze.configured == (ALL_POSTING_SCOPE,)


def test_all_posting_can_be_combined_with_explicit_scopes() -> None:
    freeze = PostingFreeze.parse("all_posting, imports.post")
    assert freeze.scopes == frozenset(POSTING_SCOPES)
    assert freeze.configured == ("all_posting", "imports.post")


@pytest.mark.parametrize(
    "raw",
    [
        "all",  # deliberately not a synonym: "all" could be misread as freezing reads too
        "import.post",
        "imports.posts",
        "imports",
        "wms",
        "imports.post;wms.post",
        "imports.post wms.post",
        "imports.post,not-a-scope",
    ],
)
def test_unknown_scope_is_rejected_loudly(raw: str) -> None:
    with pytest.raises(PostingFreezeConfigError) as excinfo:
        PostingFreeze.parse(raw)
    message = str(excinfo.value)
    assert "POSTING_FREEZE" in message
    assert "all_posting" in message
    assert excinfo.value.code == "POSTING_FREEZE_CONFIG_INVALID"


# --------------------------------------------------------------------------- method + path matching
@pytest.mark.parametrize(
    ("scope", "method", "path"),
    [(scope, method, path) for scope, commands in FROZEN_COMMANDS.items() for method, path in commands],
)
def test_matching_command_is_blocked_by_its_scope_and_by_all_posting(scope: str, method: str, path: str) -> None:
    assert PostingFreeze.parse(scope).scope_for_request(method, path) == scope
    assert PostingFreeze.parse(ALL_POSTING_SCOPE).scope_for_request(method, path) == scope


@pytest.mark.parametrize(
    ("scope", "method", "path"),
    [(scope, method, path) for scope, commands in FROZEN_COMMANDS.items() for method, path in commands],
)
def test_scope_only_blocks_its_own_commands(scope: str, method: str, path: str) -> None:
    for other_scope in POSTING_SCOPES:
        if other_scope == scope:
            continue
        assert PostingFreeze.parse(other_scope).scope_for_request(method, path) is None


@pytest.mark.parametrize(("method", "path"), NOT_FROZEN_COMMANDS)
def test_reads_preposting_unrelated_and_near_miss_commands_are_not_frozen(method: str, path: str) -> None:
    for scope in POSTING_SCOPES:
        assert PostingFreeze.parse(scope).scope_for_request(method, path) is None
    assert PostingFreeze.parse(ALL_POSTING_SCOPE).scope_for_request(method, path) is None


def test_trailing_slash_cannot_bypass_the_freeze() -> None:
    freeze = PostingFreeze.parse("imports.post")
    assert freeze.scope_for_request("POST", "/api/v1/imports/imp-1/post/") == "imports.post"
    assert freeze.scope_for_request("POST", "/api/v1/imports/imp-1/retry//") == "imports.post"
    freeze = PostingFreeze.parse("quality.post")
    assert freeze.scope_for_request("POST", "/api/v1/quality/inspections/insp-1/release-hold/") == "quality.post"


def test_lowercase_or_unknown_http_methods_do_not_slip_through() -> None:
    freeze = PostingFreeze.parse("imports.post")
    assert freeze.scope_for_request("post", "/api/v1/imports/imp-1/post") == "imports.post"
    # A verb that is not POST is routed to the same path but is not the posting command.
    assert freeze.scope_for_request("PUT", "/api/v1/imports/imp-1/post") is None


def test_manufacturing_scope_covers_mutating_methods_but_never_safe_methods() -> None:
    freeze = PostingFreeze.parse("manufacturing.post")
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        assert freeze.scope_for_request(method, "/api/v1/work-orders/wo-1") == "manufacturing.post"
    for method in ("GET", "HEAD", "OPTIONS", "TRACE"):
        assert freeze.scope_for_request(method, "/api/v1/work-orders/wo-1") is None


# --------------------------------------------------------------------------- job guards
def test_job_scope_map_matches_the_declared_scopes() -> None:
    assert JOB_SCOPES == {
        "ledger.import.process": "imports.post",
        "costing.standards.revalue": "costing.revaluation.post",
        "costing.cogs.true_up": "costing.cogs_adjustment.post",
        "costing.landedcost.allocate": "landed_cost.direct_post",
    }
    assert set(JOB_SCOPES.values()) <= set(POSTING_SCOPES)


@pytest.mark.parametrize(("job_name", "scope"), sorted(JOB_SCOPES.items()))
def test_guard_job_raises_for_frozen_scope(monkeypatch: pytest.MonkeyPatch, job_name: str, scope: str) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("POSTING_FREEZE", scope)
    get_settings.cache_clear()
    try:
        with pytest.raises(PostingFrozenError) as excinfo:
            guard_job_posting(job_name)
        error = excinfo.value
        assert error.code == "POSTING_FROZEN"
        assert error.http_status == 409
        assert error.scope == scope
        assert error.configured_scopes == (scope,)
        assert job_name in str(error)
        assert scope in str(error)
    finally:
        get_settings.cache_clear()


def test_guard_job_is_not_frozen_by_an_unrelated_scope_or_when_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import get_settings

    monkeypatch.delenv("POSTING_FREEZE", raising=False)
    get_settings.cache_clear()
    try:
        guard_job_posting("ledger.import.process")  # default OFF: no exception
        guard_job_posting("costing.cogs.true_up")

        monkeypatch.setenv("POSTING_FREEZE", "imports.post")
        get_settings.cache_clear()
        guard_job_posting("costing.cogs.true_up")  # different scope: no exception
        with pytest.raises(PostingFrozenError):
            guard_job_posting("ledger.import.process")
    finally:
        get_settings.cache_clear()


def test_unknown_scope_or_job_name_is_a_loud_configuration_error() -> None:
    with pytest.raises(PostingFreezeConfigError):
        require_posting_scope_open("imports.posts")
    with pytest.raises(PostingFreezeConfigError):
        guard_job_posting("ledger.import.process.typo")


def test_require_posting_scope_open_uses_injected_freeze() -> None:
    frozen = PostingFreeze.parse("wms.post")
    require_posting_scope_open("imports.post", operation="test", freeze=frozen)  # not frozen
    with pytest.raises(PostingFrozenError) as excinfo:
        require_posting_scope_open("wms.post", operation="test operation", freeze=frozen)
    assert excinfo.value.scope == "wms.post"
    assert "test operation" in str(excinfo.value)
