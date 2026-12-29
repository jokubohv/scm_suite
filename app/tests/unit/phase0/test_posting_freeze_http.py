"""Phase 0 posting freeze: HTTP 409 problem+json enforcement via ``TestClient(create_app())``.

No database or auth is needed: frozen commands are rejected by middleware before dependency
resolution, so every request here is sent **without** credentials or a body. A default-off or
non-frozen request therefore gets the normal 401 from the auth dependency (never 409); this is
asserted only as "not frozen", never as an auth contract.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.core.config import get_settings
from app.core.posting_freeze import ALL_POSTING_SCOPE, POSTING_SCOPES, PostingFreezeConfigError

ID = "00000000-0000-0000-0000-000000000001"

# One representative live HTTP command per explicit scope (all are in deployment/runtime.openapi.json).
FROZEN_HTTP: dict[str, tuple[tuple[str, str], ...]] = {
    "imports.post": (
        ("POST", f"/api/v1/imports/{ID}/post"),
        ("POST", f"/api/v1/imports/{ID}/retry"),
    ),
    "costing.revaluation.post": (
        ("POST", f"/api/v1/cost-revaluations/{ID}/post"),
        ("POST", f"/api/v1/cost-revaluations/{ID}/reverse"),
    ),
    "costing.cogs_adjustment.post": (
        ("POST", f"/api/v1/cogs-adjustments/{ID}/post"),
        ("POST", f"/api/v1/cogs-adjustments/{ID}/reverse"),
    ),
    "landed_cost.direct_post": (
        ("POST", f"/api/v1/landed-costs/{ID}/post"),
        ("POST", f"/api/v1/landed-costs/{ID}/reverse"),
    ),
    "manufacturing.post": (
        ("POST", "/api/v1/work-orders"),
        ("PATCH", f"/api/v1/work-orders/{ID}"),
        ("POST", f"/api/v1/work-orders/{ID}/release"),
        ("POST", f"/api/v1/work-orders/{ID}/issue"),
        ("POST", f"/api/v1/work-orders/{ID}/complete"),
        ("POST", f"/api/v1/work-orders/{ID}/close"),
        ("POST", f"/api/v1/work-order-operations/{ID}/complete"),
        ("PATCH", f"/api/v1/work-order-components/{ID}"),
        ("POST", f"/api/v1/assembly-builds/{ID}/post"),
        ("POST", f"/api/v1/assembly-builds/{ID}/reverse"),
        ("POST", f"/api/v1/assembly-unbuilds/{ID}/post"),
        ("POST", f"/api/v1/assembly-unbuilds/{ID}/reverse"),
        ("POST", f"/api/v1/wip-transactions/{ID}/post"),
        ("POST", f"/api/v1/wip-transactions/{ID}/reverse"),
    ),
    "wms.post": (
        ("POST", f"/api/v1/putaway-tasks/{ID}/complete"),
        ("POST", f"/api/v1/replenishment-tasks/{ID}/complete"),
        ("POST", f"/api/v1/status-change-tasks/{ID}/complete"),
    ),
    "quality.post": (
        ("POST", f"/api/v1/quality/inspections/{ID}/hold"),
        ("POST", f"/api/v1/quality/inspections/{ID}/release-hold"),
    ),
    "distribution.post": (
        ("POST", f"/api/v1/inventory/distributions/{ID}/post"),
        ("POST", f"/api/v1/inventory/distributions/{ID}/reverse"),
    ),
    "cost_version.activate": (("POST", f"/api/v1/cost-versions/{ID}/activate"),),
}

assert set(FROZEN_HTTP) == set(POSTING_SCOPES)


@pytest.fixture(autouse=True, scope="module")
def _clear_settings_cache_after_module():
    """Monkeypatch restores env per test; clear the cached Settings once more after the module."""
    yield
    get_settings.cache_clear()


def _set_freeze(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    if value is None:
        monkeypatch.delenv("POSTING_FREEZE", raising=False)
    else:
        monkeypatch.setenv("POSTING_FREEZE", value)
    get_settings.cache_clear()


def _assert_problem_409(response, *, scope: str) -> None:
    assert response.status_code == 409, response.text
    assert response.headers["content-type"].startswith("application/problem+json")
    body = response.json()
    assert body["type"] == "about:blank"
    assert body["title"] == "POSTING_FROZEN"
    assert body["status"] == 409
    assert body["code"] == "POSTING_FROZEN"
    assert body["scope"] == scope
    assert body["detail"]
    assert body["message"] == body["detail"]
    assert body["details"][0]["scope"] == scope
    assert body["correlation_id"]
    assert body["trace_id"]


# --------------------------------------------------------------------------- per-scope freeze
@pytest.mark.parametrize("scope", sorted(FROZEN_HTTP))
def test_frozen_scope_returns_409_problem_json_for_each_command(monkeypatch: pytest.MonkeyPatch, scope: str) -> None:
    _set_freeze(monkeypatch, scope)
    with TestClient(create_app()) as client:
        for method, path in FROZEN_HTTP[scope]:
            response = client.request(method, path)
            _assert_problem_409(response, scope=scope)
            body = response.json()
            assert body["details"][0]["method"] == method
            assert body["details"][0]["path"] == path
            assert body["details"][0]["configured"] == [scope]


def test_frozen_response_echoes_correlation_ids_and_is_blocked_before_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_freeze(monkeypatch, "imports.post")
    with TestClient(create_app()) as client:
        # No Authorization/X-API-Key header, no body: the 409 proves middleware runs before auth and
        # body validation, so no database work is reached.
        response = client.post(
            f"/api/v1/imports/{ID}/post",
            headers={"X-Request-ID": "phase0-freeze-test-01"},
        )
    _assert_problem_409(response, scope="imports.post")
    assert response.headers["X-Request-ID"] == "phase0-freeze-test-01"
    assert response.headers["X-Trace-ID"]
    body = response.json()
    assert body["correlation_id"] == "phase0-freeze-test-01"
    assert body["trace_id"] == response.headers["X-Trace-ID"]
    assert "imports.post" in body["message"]
    # GET/HEAD/OPTIONS are safe even on a path that is frozen for POST.
    with TestClient(create_app()) as client:
        for method in ("GET", "HEAD", "OPTIONS"):
            read = client.request(method, f"/api/v1/imports/{ID}/post")
            assert read.status_code != 409, (method, read.text)


def test_frozen_scope_does_not_block_other_scopes_or_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_freeze(monkeypatch, "imports.post")
    with TestClient(create_app()) as client:
        # Another scope's posting command is not frozen: normal auth 401, never 409.
        other = client.post(f"/api/v1/cost-revaluations/{ID}/post")
        assert other.status_code == 401
        assert other.json()["code"] != "POSTING_FROZEN"
        # Reads on the frozen family stay open.
        for path in (f"/api/v1/imports/{ID}", "/api/v1/imports", "/healthz"):
            read = client.get(path)
            assert read.status_code != 409, (path, read.text)
        assert client.get("/healthz").status_code == 200
        assert client.get("/healthz").json()["status"] == "ok"


def test_trailing_slash_cannot_bypass_http_freeze(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_freeze(monkeypatch, "imports.post")
    with TestClient(create_app()) as client:
        response = client.post(f"/api/v1/imports/{ID}/post/", follow_redirects=False)
    _assert_problem_409(response, scope="imports.post")


# --------------------------------------------------------------------------- default OFF
def test_default_off_yields_not_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_freeze(monkeypatch, None)
    with TestClient(create_app()) as client:
        for scope, commands in FROZEN_HTTP.items():
            for method, path in commands:
                response = client.request(method, path)
                assert response.status_code != 409, (scope, method, path, response.text)
                assert response.json().get("code") != "POSTING_FROZEN"
        assert client.get("/healthz").status_code == 200


def test_empty_setting_yields_not_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_freeze(monkeypatch, " , ")
    with TestClient(create_app()) as client:
        response = client.post(f"/api/v1/imports/{ID}/post")
    assert response.status_code == 401
    assert response.json()["code"] != "POSTING_FROZEN"


# --------------------------------------------------------------------------- umbrella + non-matches
def test_all_posting_blocks_all_nine_families(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_freeze(monkeypatch, ALL_POSTING_SCOPE)
    with TestClient(create_app()) as client:
        for scope, commands in FROZEN_HTTP.items():
            method, path = commands[0]
            response = client.request(method, path)
            _assert_problem_409(response, scope=scope)
            assert response.json()["details"][0]["configured"] == [ALL_POSTING_SCOPE]


def test_all_posting_keeps_reads_preposting_and_unrelated_writes_open(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_freeze(monkeypatch, ALL_POSTING_SCOPE)
    with TestClient(create_app()) as client:
        assert client.get("/healthz").status_code == 200
        # Reads stay open (401 is the normal unauthenticated response; the point is "not 409").
        for path in (
            f"/api/v1/imports/{ID}",
            f"/api/v1/cost-revaluations/{ID}",
            f"/api/v1/cogs-adjustments/{ID}",
            f"/api/v1/landed-costs/{ID}",
            f"/api/v1/work-orders/{ID}",
            f"/api/v1/assembly-builds/{ID}",
            f"/api/v1/quality/inspections/{ID}",
            f"/api/v1/cost-versions/{ID}",
        ):
            response = client.get(path)
            assert response.status_code == 401, (path, response.text)
            assert response.json()["code"] != "POSTING_FROZEN"
        # Pre-posting transitions and unrelated writes are not frozen.
        for method, path in (
            ("POST", f"/api/v1/imports/{ID}/validate"),
            ("POST", f"/api/v1/cost-revaluations/{ID}/approve"),
            ("POST", f"/api/v1/cogs-adjustments/{ID}/approve"),
            ("POST", f"/api/v1/landed-costs/{ID}/approve"),
            ("POST", f"/api/v1/cost-versions/{ID}/approve"),
            ("POST", f"/api/v1/quality/inspections/{ID}/complete"),
            ("POST", f"/api/v1/putaway-tasks/{ID}/start"),
            ("POST", f"/api/v1/inventory/distributions/{ID}/approve"),
            ("POST", "/api/v1/items"),
            ("POST", f"/api/v1/item-receipts/{ID}/post"),
            ("POST", f"/api/v1/vendor-bills/{ID}/post"),
        ):
            response = client.request(method, path)
            assert response.status_code == 401, (method, path, response.text)
            assert response.json()["code"] != "POSTING_FROZEN"


# --------------------------------------------------------------------------- misconfiguration
def test_unknown_scope_fails_app_creation_instead_of_silently_unfreezing(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_freeze(monkeypatch, "imports.posts")
    with pytest.raises(PostingFreezeConfigError) as excinfo:
        create_app()
    assert "POSTING_FREEZE" in str(excinfo.value)
    assert "imports.posts" in str(excinfo.value)
    assert "all_posting" in str(excinfo.value)


def test_bare_all_is_rejected_as_ambiguous(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_freeze(monkeypatch, "all")
    with pytest.raises(PostingFreezeConfigError):
        create_app()
