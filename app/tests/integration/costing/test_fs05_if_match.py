"""FS-05 ``If-Match`` optimistic concurrency on the four mutable PATCH families.

Covers every runtime PATCH spelling (canonical + legacy/canonical ``{id}`` alias for categories,
templates and estimated-landed-cost templates; the single group route): GET ETag -> PATCH If-Match
success with version increment, stale 412 ``STALE_VERSION`` with no mutation, malformed 422
``PRECONDITION_INVALID``, body/header version mismatch 422, quoted/weak ETag forms, and absent
header preserving the pre-existing unconditional PATCH behaviour.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.tests.integration.costing.conftest import create_category, idem

pytestmark = pytest.mark.integration

MALFORMED = ("not-a-version", "0", "-1", "*", '"2', '2"', "1, 2", "  ")


def _detail(response: Any, context: str) -> dict[str, Any]:
    body = response.json()
    assert response.status_code == 200, (context, response.status_code, body)
    assert isinstance(body.get("version"), int), (context, body)
    assert response.headers.get("etag") == f'"{body["version"]}"', (context, response.headers)
    return body


async def _get(client: Any, path: str) -> dict[str, Any]:
    return _detail(await client.get(path), f"GET {path}")


def _assert_problem(response: Any, status: int, code: str, context: str) -> None:
    assert response.status_code == status, (context, response.status_code, response.text)
    assert response.json()["code"] == code, (context, response.text)


async def test_cost_category_patch_if_match_canonical_alias_and_stale(client: Any) -> None:
    category = await create_category(client, code=f"CAT{uuid.uuid4().hex[:6]}", category_type="FREIGHT")
    cid = category["id"]
    canonical = f"/api/v1/cost-categories/{cid}"

    first = await _get(client, canonical)
    assert first["version"] == 1 and first["name"] == category["name"]
    listing = await client.get("/api/v1/cost-categories")
    assert [item["version"] for item in listing.json()["items"] if item["id"] == cid] == [1]

    # Legacy {id} alias mounts the same PATCH handler and honours If-Match.
    patched = await client.patch(
        f"/api/v1/cost-categories/{cid}",
        json={"name": "Alias rename"},
        headers={"If-Match": '"1"'},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["name"] == "Alias rename"
    assert patched.json()["version"] == 2

    second = await _get(client, canonical)
    assert second["version"] == 2 and second["name"] == "Alias rename"

    # Stale If-Match (previous ETag) -> 412 STALE_VERSION, no mutation.
    stale = await client.patch(
        canonical, json={"name": "Stale rename"}, headers={"If-Match": '"1"'}
    )
    _assert_problem(stale, 412, "STALE_VERSION", "stale category patch")
    assert (await _get(client, canonical))["name"] == "Alias rename"
    assert (await _get(client, canonical))["version"] == 2

    # Weak ETag is tolerated.
    weak = await client.patch(
        canonical, json={"name": "Weak rename"}, headers={"If-Match": 'W/"2"'}
    )
    assert weak.status_code == 200, weak.text
    assert weak.json()["version"] == 3

    # Malformed preconditions -> 422 PRECONDITION_INVALID, no mutation.
    for bad in MALFORMED:
        response = await client.patch(canonical, json={"name": "Bad header"}, headers={"If-Match": bad})
        _assert_problem(response, 422, "PRECONDITION_INVALID", f"malformed {bad!r}")
    current = await _get(client, canonical)
    assert current["version"] == 3 and current["name"] == "Weak rename"

    # Body-carried version that contradicts If-Match -> 422 (even though CostCategoryUpdate
    # ignores unknown fields when typing the body).
    mismatch = await client.patch(
        canonical,
        json={"name": "Mismatch", "version": 2},
        headers={"If-Match": '"3"'},
    )
    _assert_problem(mismatch, 422, "PRECONDITION_INVALID", "category body/header mismatch")
    assert (await _get(client, canonical))["version"] == 3

    # Matching body version is accepted.
    matched = await client.patch(
        canonical,
        json={"name": "Matched", "version": 3},
        headers={"If-Match": '"3"'},
    )
    assert matched.status_code == 200, matched.text
    assert matched.json()["version"] == 4

    # Absent header preserves the existing unconditional PATCH behaviour.
    absent = await client.patch(canonical, json={"name": "No precondition"}, headers=idem())
    assert absent.status_code == 200, absent.text
    assert absent.json()["version"] == 5
    assert (await client.get(canonical)).status_code == 200


async def test_cost_template_patch_if_match_canonical_alias_stale_and_lines(client: Any) -> None:
    category = await create_category(client, code=f"MAT{uuid.uuid4().hex[:6]}")
    template = await client.post(
        "/api/v1/cost-templates",
        json={
            "code": f"TPL-{uuid.uuid4().hex[:6]}",
            "name": "Template one",
            "lines": [{"cost_category_id": category["id"], "percentage": "10"}],
        },
        headers=idem(),
    )
    assert template.status_code == 201, template.text
    tid = template.json()["id"]
    assert template.json()["version"] == 1
    canonical = f"/api/v1/cost-templates/{tid}"

    first = await _get(client, canonical)
    assert first["version"] == 1 and len(first["lines"]) == 1

    patched = await client.patch(canonical, json={"name": "Template two"}, headers={"If-Match": '"1"'})
    assert patched.status_code == 200, patched.text
    assert patched.json()["name"] == "Template two"
    assert patched.json()["version"] == 2

    second = await _get(client, canonical)
    assert second["version"] == 2 and second["name"] == "Template two"

    # Stale PATCH with a line replacement must not delete/replace lines.
    stale = await client.patch(
        canonical,
        json={"name": "Stale", "lines": []},
        headers={"If-Match": '"1"'},
    )
    _assert_problem(stale, 412, "STALE_VERSION", "stale template patch")
    after_stale = await _get(client, canonical)
    assert after_stale["version"] == 2 and after_stale["name"] == "Template two"
    assert len(after_stale["lines"]) == 1

    for bad in ("junk", "0", "*"):
        response = await client.patch(canonical, json={"name": "Bad"}, headers={"If-Match": bad})
        _assert_problem(response, 422, "PRECONDITION_INVALID", f"template malformed {bad!r}")

    mismatch = await client.patch(
        canonical, json={"name": "Mismatch", "version": 1}, headers={"If-Match": '"2"'}
    )
    _assert_problem(mismatch, 422, "PRECONDITION_INVALID", "template body/header mismatch")
    assert (await _get(client, canonical))["version"] == 2

    absent = await client.patch(canonical, json={"name": "Template three"}, headers=idem())
    assert absent.status_code == 200, absent.text
    assert absent.json()["version"] == 3


async def test_elc_template_patch_if_match_canonical_alias_and_stale(client: Any) -> None:
    category = await create_category(client, code=f"ELC{uuid.uuid4().hex[:6]}", category_type="FREIGHT")
    template = await client.post(
        "/api/v1/estimated-landed-cost-templates",
        json={
            "code": f"ELC-{uuid.uuid4().hex[:6]}",
            "name": "ELC one",
            "currency_code": "USD",
            "lines": [
                {
                    "cost_category_id": category["id"],
                    "allocation_basis": "AMOUNT",
                    "default_percent": "10",
                }
            ],
        },
        headers=idem(),
    )
    assert template.status_code == 201, template.text
    tid = template.json()["id"]
    assert template.json()["version"] == 1
    canonical = f"/api/v1/estimated-landed-cost-templates/{tid}"

    first = await _get(client, canonical)
    assert first["version"] == 1

    patched = await client.patch(canonical, json={"name": "ELC alias"}, headers={"If-Match": '"1"'})
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2 and patched.json()["name"] == "ELC alias"

    second = await _get(client, canonical)
    assert second["version"] == 2

    stale = await client.patch(
        canonical,
        json={"name": "ELC stale", "lines": []},
        headers={"If-Match": str(second["version"] - 1)},
    )
    _assert_problem(stale, 412, "STALE_VERSION", "stale ELC patch")
    after_stale = await _get(client, canonical)
    assert after_stale["name"] == "ELC alias"
    assert after_stale["version"] == 2
    assert len(after_stale["lines"]) == 1

    for bad in ("bad", "-2", "0"):
        response = await client.patch(canonical, json={"name": "Bad"}, headers={"If-Match": bad})
        _assert_problem(response, 422, "PRECONDITION_INVALID", f"ELC malformed {bad!r}")

    mismatch = await client.patch(
        canonical, json={"name": "Mismatch", "version": 1}, headers={"If-Match": '"2"'}
    )
    _assert_problem(mismatch, 422, "PRECONDITION_INVALID", "ELC body/header mismatch")
    assert (await _get(client, canonical))["version"] == 2

    absent = await client.patch(canonical, json={"name": "ELC three"}, headers=idem())
    assert absent.status_code == 200, absent.text
    assert absent.json()["version"] == 3


async def test_location_costing_group_patch_if_match_and_cross_path_etag(client: Any) -> None:
    group = await client.post(
        "/api/v1/location-costing-groups",
        json={"code": f"GRP-{uuid.uuid4().hex[:6]}", "name": "Group one", "currency_code": "USD"},
        headers=idem(),
    )
    assert group.status_code == 201, group.text
    gid = group.json()["id"]
    assert group.json()["version"] == 1
    canonical = f"/api/v1/location-costing-groups/{gid}"
    # GET is also mounted at the canonical /{id} alias; the PATCH route is only /{group_id}.
    detail = await _get(client, f"/api/v1/location-costing-groups/{gid}")

    patched = await client.patch(
        canonical, json={"name": "Group two"}, headers={"If-Match": str(detail["version"])}
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["name"] == "Group two"
    assert patched.json()["version"] == 2

    refreshed = await _get(client, canonical)
    assert refreshed["version"] == 2

    stale = await client.patch(canonical, json={"name": "Stale"}, headers={"If-Match": '"1"'})
    _assert_problem(stale, 412, "STALE_VERSION", "stale group patch")
    assert (await _get(client, canonical))["name"] == "Group two"
    assert (await _get(client, canonical))["version"] == 2

    for bad in ("abc", "0", "*", '"2'):
        response = await client.patch(canonical, json={"name": "Bad"}, headers={"If-Match": bad})
        _assert_problem(response, 422, "PRECONDITION_INVALID", f"group malformed {bad!r}")

    mismatch = await client.patch(
        canonical, json={"name": "Mismatch", "version": 1}, headers={"If-Match": '"2"'}
    )
    _assert_problem(mismatch, 422, "PRECONDITION_INVALID", "group body/header mismatch")
    assert (await _get(client, canonical))["version"] == 2

    absent = await client.patch(canonical, json={"name": "Group three"}, headers=idem())
    assert absent.status_code == 200, absent.text
    assert absent.json()["version"] == 3


async def test_all_fs05_patch_operations_declare_optional_if_match() -> None:
    """The seven runtime FS-05 PATCH operations (canonical + ``{id}`` aliases) all expose an
    optional ``If-Match`` header parameter in the generated OpenAPI document."""
    from fastapi import FastAPI

    from app.api.routers.costing import router

    app = FastAPI()
    app.include_router(router)
    schema = app.openapi()
    expected = {
        ("patch", "/api/v1/cost-categories/{category_id}"),
        ("patch", "/api/v1/cost-categories/{id}"),
        ("patch", "/api/v1/cost-templates/{template_id}"),
        ("patch", "/api/v1/cost-templates/{id}"),
        ("patch", "/api/v1/estimated-landed-cost-templates/{template_id}"),
        ("patch", "/api/v1/estimated-landed-cost-templates/{id}"),
        ("patch", "/api/v1/location-costing-groups/{group_id}"),
    }
    found = {
        (method, path)
        for path, item in schema["paths"].items()
        for method in item
        if method == "patch"
    }
    assert expected <= found, expected - found
    for method, path in expected:
        headers = [
            parameter
            for parameter in schema["paths"][path][method].get("parameters", [])
            if parameter.get("in") == "header" and parameter.get("name") == "If-Match"
        ]
        assert len(headers) == 1, (path, headers)
        assert headers[0].get("required") is not True, path
