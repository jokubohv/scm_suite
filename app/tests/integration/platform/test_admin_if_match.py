"""FS-00 admin If-Match optimistic concurrency (review 23 MAJOR-3 / R-12 follow-up).

Covers the six FS-00 admin PATCH/PUT resources that previously ignored ``If-Match``:

* ``PATCH /api/v1/admin/users/{user_id}`` (``platform.app_user.version``)
* ``PATCH /api/v1/admin/roles/{role_id}`` (``platform.role.version``)
* ``PATCH /api/v1/admin/sso-connections/{connection_id}`` (``platform.tenant_sso_connection.version``)
* ``PATCH /api/v1/admin/flags/{flag_key}`` and ``PUT /api/v1/admin/feature-flags/{flag_key}``
  (``platform.feature_flag.version``)
* ``PATCH/PUT /api/v1/admin/tenant-settings/{namespace}/{key}`` (row ``version``)
* ``PATCH /api/v1/admin/tenant-settings`` (aggregate anchor ``platform.tenant_setting`` row
  ``platform/tenant_settings.__version``)

For each route: GET/detail/list exposes the usable version (or list-item version), a matching
``If-Match`` success increments the version exactly once, stale ``If-Match`` returns
``412 STALE_VERSION`` without mutating state or writing audit/outbox/session side effects, malformed
headers return ``422 PRECONDITION_INVALID``, and an absent header preserves legacy behaviour. Business
guards (last-admin, template immutability, SSO state, role reassignment) remain enforced.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import func, insert, select

from app.core.models import platform as p
from app.tests.integration.platform.support import (
    assign_role,
    connection_payload,
    create_identity,
    create_membership,
    create_role,
    seed_admin_tenant,
)

pytestmark = pytest.mark.integration

FULL_SCOPES = (
    "platform.role.manage",
    "platform.users.manage",
    "platform.invitations.manage",
    "platform.sessions.revoke",
    "platform.data_scope.manage",
    "platform.admin",
    "platform.flag.manage",
    "platform.sso.manage",
    "platform.sso.read",
)


# --------------------------------------------------------------------------- helpers ----------
def _unique(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:8].upper()}"


def _headers(world: dict[str, Any], if_match: str | None = None) -> dict[str, str]:
    headers = dict(world["headers"])
    if if_match is not None:
        headers["If-Match"] = if_match
    return headers


def _assert_error(response: Any, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    payload = response.json()
    assert payload["code"] == code, payload
    assert payload["status"] == status, payload
    return payload


def _assert_stale(response: Any, *, resource: str, expected: int, current: int) -> None:
    payload = _assert_error(response, 412, "STALE_VERSION")
    assert payload["details"] == [
        {"resource": resource, "expected_version": expected, "current_version": current}
    ]


def _assert_precondition_invalid(response: Any) -> None:
    payload = _assert_error(response, 422, "PRECONDITION_INVALID")
    assert payload["details"] == [{"field": "If-Match"}]


async def _actor(session: Any, prefix: str) -> dict[str, Any]:
    actor = await seed_admin_tenant(session, code=_unique(prefix), scopes=FULL_SCOPES)
    await session.flush()
    return actor


async def _audit_count(
    session: Any,
    tenant_id: Any,
    *,
    resource_type: str | None = None,
    resource_id: Any = None,
    action: str | None = None,
) -> int:
    stmt = select(func.count()).select_from(p.audit_event).where(p.audit_event.c.tenant_id == tenant_id)
    if resource_type is not None:
        stmt = stmt.where(p.audit_event.c.resource_type == resource_type)
    if resource_id is not None:
        stmt = stmt.where(p.audit_event.c.resource_id == str(resource_id))
    if action is not None:
        stmt = stmt.where(p.audit_event.c.action == action)
    return int((await session.execute(stmt)).scalar_one())


async def _outbox_count(session: Any, tenant_id: Any, *, event_type: str | None = None) -> int:
    stmt = select(func.count()).select_from(p.outbox_event).where(p.outbox_event.c.tenant_id == tenant_id)
    if event_type is not None:
        stmt = stmt.where(p.outbox_event.c.event_type == event_type)
    return int((await session.execute(stmt)).scalar_one())


async def _seed_session(session: Any, tenant_id: Any, membership: dict[str, Any]) -> Any:
    session_id = uuid4()
    now = datetime.now(UTC)
    await session.execute(
        insert(p.user_session).values(
            id=session_id,
            tenant_id=tenant_id,
            app_user_id=membership["app_user_id"],
            identity_id=membership["identity_id"],
            refresh_token_hash=f"hash-{uuid4().hex}",
            status="ACTIVE",
            issued_at=now,
            expires_at=now + timedelta(days=7),
        )
    )
    await session.flush()
    return session_id


async def _session_status(session: Any, session_id: Any) -> str:
    return str(
        (
            await session.execute(select(p.user_session.c.status).where(p.user_session.c.id == session_id))
        ).scalar_one()
    )


# --------------------------------------------------------------------------- users ------------
async def test_user_patch_if_match_etag_stale_guards_and_legacy(app_client: Any, db_session: Any) -> None:
    actor = await _actor(db_session, "IM-USR")
    target_email = f"target-{uuid4().hex[:8]}@example.test"
    target_identity = await create_identity(db_session, email=target_email)
    target = await create_membership(
        db_session,
        tenant_id=actor["tenant_id"],
        identity_id=target_identity,
        email=target_email,
        scopes=(),
    )
    readonly_role = await create_role(
        db_session, tenant_id=actor["tenant_id"], code=_unique("READONLY"), scopes=("items.read",)
    )
    target_session = await _seed_session(db_session, actor["tenant_id"], target)
    await db_session.flush()

    path = f"/api/v1/admin/users/{target['app_user_id']}"
    detail = await app_client.get(path, headers=actor["headers"])
    assert detail.status_code == 200, detail.text
    assert detail.json()["version"] == 1
    assert detail.headers["etag"] == '"1"'

    listed = await app_client.get("/api/v1/admin/users", headers=actor["headers"])
    assert listed.status_code == 200, listed.text
    row = next(item for item in listed.json()["items"] if item["app_user_id"] == str(target["app_user_id"]))
    assert row["version"] == 1

    # Matching If-Match (ETag roundtrip) succeeds and increments version exactly once.
    patched = await app_client.patch(
        path,
        json={"display_name": "Updated Member", "locale": "en-US"},
        headers=_headers(actor, detail.headers["etag"]),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2
    assert patched.json()["display_name"] == "Updated Member"
    moved = await app_client.get(path, headers=actor["headers"])
    assert moved.headers["etag"] == '"2"'
    assert moved.json()["version"] == 2

    # Stale attempt (old ETag) with a role + profile + suspend payload must not write anything.
    audits_before = await _audit_count(db_session, actor["tenant_id"], resource_type="app_user")
    outbox_before = await _outbox_count(db_session, actor["tenant_id"])
    stale = await app_client.patch(
        path,
        json={
            "display_name": "Should Not Apply",
            "membership_status": "SUSPENDED",
            "role_ids": [str(readonly_role)],
        },
        headers=_headers(actor, '"1"'),
    )
    _assert_stale(stale, resource="app_user", expected=1, current=2)
    after_stale = await app_client.get(path, headers=actor["headers"])
    assert after_stale.json()["version"] == 2
    assert after_stale.json()["display_name"] == "Updated Member"
    assert after_stale.json()["membership_status"] == "ACTIVE"
    assert after_stale.json()["roles"] == []
    assert await _session_status(db_session, target_session) == "ACTIVE"
    assert await _audit_count(db_session, actor["tenant_id"], resource_type="app_user") == audits_before
    assert await _outbox_count(db_session, actor["tenant_id"]) == outbox_before

    # Weak ETag is accepted; success bumps version.
    weak = await app_client.patch(
        path,
        json={"display_name": "Weak ETag Member"},
        headers=_headers(actor, 'W/"2"'),
    )
    assert weak.status_code == 200, weak.text
    assert weak.json()["version"] == 3
    assert weak.json()["display_name"] == "Weak ETag Member"

    # Malformed / zero / negative / wildcard preconditions are 422 PRECONDITION_INVALID.
    for bad in ("abc", "0", "-3", '"3', "*", "W/1"):
        response = await app_client.patch(
            path, json={"display_name": "Bad Precondition"}, headers=_headers(actor, bad)
        )
        _assert_precondition_invalid(response)

    # Suspending with the current ETag still revokes active sessions (existing semantics preserved).
    current = await app_client.get(path, headers=actor["headers"])
    suspended = await app_client.patch(
        path,
        json={"membership_status": "SUSPENDED"},
        headers=_headers(actor, current.headers["etag"]),
    )
    assert suspended.status_code == 200, suspended.text
    assert suspended.json()["version"] == 4
    assert suspended.json()["membership_status"] == "SUSPENDED"
    assert await _session_status(db_session, target_session) == "REVOKED"

    # Last-admin guard still fires before any version write.
    actor_path = f"/api/v1/admin/users/{actor['app_user_id']}"
    actor_detail = await app_client.get(actor_path, headers=actor["headers"])
    assert actor_detail.status_code == 200, actor_detail.text
    guard = await app_client.patch(
        actor_path,
        json={"membership_status": "SUSPENDED"},
        headers=_headers(actor, actor_detail.headers["etag"]),
    )
    assert guard.status_code == 409, guard.text
    assert guard.json()["code"] == "LAST_TENANT_ADMIN"
    actor_after = await app_client.get(actor_path, headers=actor["headers"])
    assert actor_after.json()["version"] == actor_detail.json()["version"]
    assert actor_after.json()["membership_status"] == "ACTIVE"

    # Absent header keeps the legacy unconditional update path (still bumps the exposed version).
    legacy = await app_client.patch(
        path, json={"display_name": "Legacy Member"}, headers=actor["headers"]
    )
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["version"] == 5
    assert legacy.json()["display_name"] == "Legacy Member"


# --------------------------------------------------------------------------- roles ------------
async def test_role_patch_if_match_etag_stale_template_and_reassign(app_client: Any, db_session: Any) -> None:
    actor = await _actor(db_session, "IM-ROL")
    role_id = await create_role(
        db_session,
        tenant_id=actor["tenant_id"],
        code=_unique("CUSTOM"),
        scopes=("items.read", "items.update"),
    )
    await db_session.flush()
    path = f"/api/v1/admin/roles/{role_id}"

    detail = await app_client.get(path, headers=actor["headers"])
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["version"] == 1
    assert body["role"]["version"] == 1
    assert detail.headers["etag"] == '"1"'
    listed = await app_client.get("/api/v1/admin/roles", headers=actor["headers"])
    row = next(item for item in listed.json()["items"] if item["id"] == str(role_id))
    assert row["version"] == 1

    patched = await app_client.patch(
        path,
        json={"name": "Renamed Custom Role", "description": "updated"},
        headers=_headers(actor, detail.headers["etag"]),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2
    assert patched.json()["name"] == "Renamed Custom Role"

    audits_before = await _audit_count(
        db_session, actor["tenant_id"], resource_type="role", resource_id=role_id, action="role.updated"
    )
    outbox_before = await _outbox_count(db_session, actor["tenant_id"])
    stale = await app_client.patch(
        path,
        json={"name": "Stale Rename"},
        headers=_headers(actor, '"1"'),
    )
    _assert_stale(stale, resource="role", expected=1, current=2)
    after = await app_client.get(path, headers=actor["headers"])
    assert after.headers["etag"] == '"2"'
    assert after.json()["role"]["name"] == "Renamed Custom Role"
    assert await _audit_count(
        db_session, actor["tenant_id"], resource_type="role", resource_id=role_id, action="role.updated"
    ) == audits_before
    assert await _outbox_count(db_session, actor["tenant_id"]) == outbox_before

    for bad in ("nope", "0", "-2", '"2'):
        response = await app_client.patch(path, json={"name": "Bad"}, headers=_headers(actor, bad))
        _assert_precondition_invalid(response)

    # Template immutability is still enforced (and makes no version/audit changes).
    template_id = await create_role(
        db_session,
        tenant_id=actor["tenant_id"],
        code=_unique("tpl"),
        scopes=(),
        is_template=True,
        is_system=True,
        is_editable=False,
    )
    await db_session.flush()
    template_path = f"/api/v1/admin/roles/{template_id}"
    template_detail = await app_client.get(template_path, headers=actor["headers"])
    assert template_detail.json()["version"] == 1
    template_audit_before = await _audit_count(
        db_session, actor["tenant_id"], resource_type="role", resource_id=template_id
    )
    template_guard = await app_client.patch(
        template_path,
        json={"name": "Renamed Template"},
        headers=_headers(actor, template_detail.headers["etag"]),
    )
    assert template_guard.status_code == 409, template_guard.text
    assert template_guard.json()["code"] == "TEMPLATE_IMMUTABLE"
    template_after = await app_client.get(template_path, headers=actor["headers"])
    assert template_after.json()["version"] == 1
    assert template_after.json()["role"]["name"] != "Renamed Template"
    assert await _audit_count(
        db_session, actor["tenant_id"], resource_type="role", resource_id=template_id
    ) == template_audit_before

    # Reassignment is guarded by If-Match: stale attempts must not move assignments.
    source_role = await create_role(
        db_session, tenant_id=actor["tenant_id"], code=_unique("SRC"), scopes=("items.read",)
    )
    target_role = await create_role(
        db_session, tenant_id=actor["tenant_id"], code=_unique("DST"), scopes=("items.read",)
    )
    member_identity = await create_identity(db_session, email=f"member-{uuid4().hex[:8]}@example.test")
    member = await create_membership(
        db_session,
        tenant_id=actor["tenant_id"],
        identity_id=member_identity,
        email=f"member-{member_identity}@example.test",
        scopes=(),
    )
    await assign_role(
        db_session, tenant_id=actor["tenant_id"], user_id=member["app_user_id"], role_id=source_role
    )
    await db_session.flush()

    source_path = f"/api/v1/admin/roles/{source_role}"
    source_detail = await app_client.get(source_path, headers=actor["headers"])
    assert source_detail.json()["version"] == 1
    stale_reassign = await app_client.patch(
        source_path,
        json={"reassign_to_role_id": str(target_role)},
        headers=_headers(actor, '"99"'),
    )
    _assert_stale(stale_reassign, resource="role", expected=99, current=1)
    member_detail = await app_client.get(
        f"/api/v1/admin/users/{member['app_user_id']}", headers=actor["headers"]
    )
    source_code = (
        await db_session.execute(select(p.role.c.code).where(p.role.c.id == source_role))
    ).scalar_one()
    target_code = (
        await db_session.execute(select(p.role.c.code).where(p.role.c.id == target_role))
    ).scalar_one()
    assert source_code in member_detail.json()["roles"]  # still assigned to source_role
    assert target_code not in member_detail.json()["roles"]

    reassigned = await app_client.patch(
        source_path,
        json={"reassign_to_role_id": str(target_role), "inactive": True},
        headers=_headers(actor, source_detail.headers["etag"]),
    )
    assert reassigned.status_code == 200, reassigned.text
    assert reassigned.json()["version"] == 2
    assert reassigned.json()["inactive"] is True
    member_after = await app_client.get(
        f"/api/v1/admin/users/{member['app_user_id']}", headers=actor["headers"]
    )
    assert target_code in member_after.json()["roles"]
    assert source_code not in member_after.json()["roles"]

    # Absent header keeps the legacy unconditional path.
    legacy = await app_client.patch(path, json={"description": "legacy"}, headers=actor["headers"])
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["version"] == 3
    assert legacy.json()["description"] == "legacy"


# --------------------------------------------------------------------------- SSO --------------
async def test_sso_connection_patch_if_match_etag_stale_and_state_guard(
    app_client: Any, db_session: Any
) -> None:
    actor = await _actor(db_session, "IM-SSO")
    created = await app_client.post(
        "/api/v1/admin/sso-connections", json=connection_payload(), headers=actor["headers"]
    )
    assert created.status_code == 201, created.text
    connection = created.json()
    connection_id = connection["id"]
    assert connection["version"] == 1
    path = f"/api/v1/admin/sso-connections/{connection_id}"

    detail = await app_client.get(path, headers=actor["headers"])
    assert detail.status_code == 200, detail.text
    assert detail.json()["version"] == 1
    assert detail.headers["etag"] == '"1"'
    listed = await app_client.get("/api/v1/admin/sso-connections", headers=actor["headers"])
    row = next(item for item in listed.json()["items"] if item["id"] == connection_id)
    assert row["version"] == 1

    patched = await app_client.patch(
        path,
        json={"name": "Acme IdP v2"},
        headers=_headers(actor, detail.headers["etag"]),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2
    assert patched.json()["name"] == "Acme IdP v2"

    audits_before = await _audit_count(
        db_session, actor["tenant_id"], action="sso.connection.updated", resource_id=connection_id
    )
    outbox_before = await _outbox_count(
        db_session, actor["tenant_id"], event_type="sso.connection.updated"
    )
    stale = await app_client.patch(
        path,
        json={"name": "Stale Name", "jit_provisioning": False},
        headers=_headers(actor, '"1"'),
    )
    _assert_stale(stale, resource="tenant_sso_connection", expected=1, current=2)
    after = await app_client.get(path, headers=actor["headers"])
    assert after.headers["etag"] == '"2"'
    assert after.json()["name"] == "Acme IdP v2"
    assert after.json()["version"] == 2
    assert await _audit_count(
        db_session, actor["tenant_id"], action="sso.connection.updated", resource_id=connection_id
    ) == audits_before
    assert await _outbox_count(
        db_session, actor["tenant_id"], event_type="sso.connection.updated"
    ) == outbox_before

    for bad in ("bad", "0", "-1", '"2'):
        response = await app_client.patch(path, json={"name": "Bad"}, headers=_headers(actor, bad))
        _assert_precondition_invalid(response)

    # SSO state guard (stale-safe): only DRAFT/DISABLED are patchable; matching ETag still 422.
    state_guard = await app_client.patch(
        path,
        json={"status": "ACTIVE"},
        headers=_headers(actor, after.headers["etag"]),
    )
    assert state_guard.status_code == 422, state_guard.text
    assert state_guard.json()["code"] == "SSO_CONNECTION_INVALID"
    state_after = await app_client.get(path, headers=actor["headers"])
    assert state_after.json()["version"] == 2
    assert state_after.json()["status"] == "DRAFT"

    # Weak ETag accepted; version increments once.
    weak = await app_client.patch(
        path,
        json={"jit_provisioning": False},
        headers=_headers(actor, 'W/"2"'),
    )
    assert weak.status_code == 200, weak.text
    assert weak.json()["version"] == 3
    assert weak.json()["jit_provisioning"] is False

    # Absent header preserves legacy unconditional path.
    legacy = await app_client.patch(path, json={"name": "Acme IdP v4"}, headers=actor["headers"])
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["version"] == 4


# --------------------------------------------------------------------------- flags ------------
async def test_flags_patch_and_put_if_match_stale_idempotent_and_legacy(
    app_client: Any, db_session: Any
) -> None:
    actor = await _actor(db_session, "IM-FLG")
    flag_key = f"inventory.if_match_{uuid4().hex[:8]}"
    patch_path = f"/api/v1/admin/flags/{flag_key}"
    put_path = f"/api/v1/admin/feature-flags/{flag_key}"

    created = await app_client.patch(
        patch_path,
        json={"is_enabled": True, "notes": "enable"},
        headers=actor["headers"],
    )
    assert created.status_code == 200, created.text
    assert created.json()["version"] == 1

    detail = await app_client.get(patch_path, headers=actor["headers"])
    assert detail.status_code == 200, detail.text
    assert detail.json()["version"] == 1
    assert detail.headers["etag"] == '"1"'
    listed = await app_client.get("/api/v1/admin/flags", headers=actor["headers"])
    row = next(item for item in listed.json()["items"] if item["flag_key"] == flag_key)
    assert row["version"] == 1

    patched = await app_client.patch(
        patch_path,
        json={"is_enabled": False, "notes": "disable"},
        headers=_headers(actor, detail.headers["etag"]),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2

    audits_before = await _audit_count(
        db_session, actor["tenant_id"], resource_type="feature_flag", action="platform.flag.changed"
    )
    outbox_before = await _outbox_count(
        db_session, actor["tenant_id"], event_type="platform.flag.changed"
    )
    stale = await app_client.patch(
        patch_path,
        json={"is_enabled": True, "notes": "stale"},
        headers=_headers(actor, '"1"'),
    )
    _assert_stale(stale, resource="feature_flag", expected=1, current=2)
    after = await app_client.get(patch_path, headers=actor["headers"])
    assert after.json()["version"] == 2
    assert after.json()["is_enabled"] is False
    assert await _audit_count(
        db_session, actor["tenant_id"], resource_type="feature_flag", action="platform.flag.changed"
    ) == audits_before
    assert await _outbox_count(
        db_session, actor["tenant_id"], event_type="platform.flag.changed"
    ) == outbox_before

    # Idempotent no-op with matching If-Match returns the row unchanged (no version bump/audit).
    noop = await app_client.patch(
        patch_path,
        json={"is_enabled": False, "notes": "disable"},
        headers=_headers(actor, '"2"'),
    )
    assert noop.status_code == 200, noop.text
    assert noop.json()["version"] == 2
    assert await _audit_count(
        db_session, actor["tenant_id"], resource_type="feature_flag", action="platform.flag.changed"
    ) == audits_before

    for bad in ("bad", "0", "-5", '"2', "*"):
        response = await app_client.patch(
            patch_path, json={"is_enabled": True}, headers=_headers(actor, bad)
        )
        _assert_precondition_invalid(response)

    # If-Match on a not-yet-created flag is stale (implicit current version 0); no row/audit written.
    absent_key = f"inventory.absent_{uuid4().hex[:8]}"
    absent_path = f"/api/v1/admin/flags/{absent_key}"
    absent_stale = await app_client.patch(
        absent_path, json={"is_enabled": True}, headers=_headers(actor, '"1"')
    )
    _assert_stale(absent_stale, resource="feature_flag", expected=1, current=0)
    assert (await app_client.get(absent_path, headers=actor["headers"])).status_code == 404

    # The runtime-only PATCH and the spec PUT alias share the same flag version.
    put = await app_client.put(
        put_path,
        json={"is_enabled": True, "notes": "via put"},
        headers=_headers(actor, after.headers["etag"]),
    )
    assert put.status_code == 200, put.text
    assert put.json()["version"] == 3
    put_after = await app_client.get(put_path.replace("/feature-flags/", "/flags/"), headers=actor["headers"])
    assert put_after.json()["version"] == 3
    put_stale = await app_client.put(
        put_path,
        json={"is_enabled": False, "notes": "stale put"},
        headers=_headers(actor, '"2"'),
    )
    _assert_stale(put_stale, resource="feature_flag", expected=2, current=3)

    # Absent header preserves the legacy unconditional path.
    legacy = await app_client.patch(
        patch_path, json={"is_enabled": False, "notes": "legacy"}, headers=actor["headers"]
    )
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["version"] == 4


# --------------------------------------------------------------------------- tenant settings ----
async def test_tenant_settings_if_match_single_bulk_anchor_and_reserved_key(
    app_client: Any, db_session: Any
) -> None:
    actor = await _actor(db_session, "IM-SET")
    base = "/api/v1/admin/tenant-settings"
    key_path = f"{base}/inventory/default_lead_time_days"

    initial = await app_client.get(base, headers=actor["headers"])
    assert initial.status_code == 200, initial.text
    assert initial.json()["items"] == []
    assert initial.json()["version"] == 1
    assert initial.headers["etag"] == '"1"'

    # Creating a single key uses the legacy no-If-Match path (absent row -> version 1).
    created = await app_client.put(
        key_path, json={"value": 7, "value_type": "NUMBER"}, headers=actor["headers"]
    )
    assert created.status_code == 200, created.text
    assert created.json()["version"] == 1

    listed = await app_client.get(base, headers=actor["headers"])
    assert listed.status_code == 200, listed.text
    payload = listed.json()
    assert payload["version"] == 2
    assert listed.headers["etag"] == '"2"'
    item = next(entry for entry in payload["items"] if entry["key"] == "default_lead_time_days")
    assert item["version"] == 1

    # Single-key PATCH accepts the list item's version and increments row + aggregate versions.
    single = await app_client.patch(
        key_path,
        json={"value": 9, "value_type": "NUMBER"},
        headers=_headers(actor, '"1"'),
    )
    assert single.status_code == 200, single.text
    assert single.json()["version"] == 2
    assert single.json()["value"] == 9
    after_single = await app_client.get(base, headers=actor["headers"])
    assert after_single.json()["version"] == 3
    assert next(e for e in after_single.json()["items"] if e["key"] == "default_lead_time_days")["version"] == 2

    audits_before = await _audit_count(
        db_session, actor["tenant_id"], resource_type="tenant_setting", action="tenant_setting.updated"
    )
    stale_single = await app_client.patch(
        key_path,
        json={"value": 99, "value_type": "NUMBER"},
        headers=_headers(actor, '"1"'),
    )
    _assert_stale(stale_single, resource="tenant_setting", expected=1, current=2)
    assert await _audit_count(
        db_session, actor["tenant_id"], resource_type="tenant_setting", action="tenant_setting.updated"
    ) == audits_before
    unchanged = await app_client.get(base, headers=actor["headers"])
    assert unchanged.json()["version"] == 3
    assert next(e for e in unchanged.json()["items"] if e["key"] == "default_lead_time_days")["value"] == 9

    for bad in ("bad", "0", "-1", '"2'):
        response = await app_client.patch(
            key_path, json={"value": 10, "value_type": "NUMBER"}, headers=_headers(actor, bad)
        )
        _assert_precondition_invalid(response)

    # Bulk PATCH uses the top-level aggregate version (ETag from GET list).
    bulk = await app_client.patch(
        base,
        json={
            "settings": [
                {"namespace": "inventory", "key": "default_lead_time_days", "value": 10, "value_type": "NUMBER"},
                {"namespace": "wms", "key": "pick_sequence", "value": "FIFO", "value_type": "STRING"},
            ]
        },
        headers=_headers(actor, after_single.headers["etag"]),
    )
    assert bulk.status_code == 200, bulk.text
    bulk_body = bulk.json()
    assert bulk_body["version"] == 4
    by_key = {(entry["namespace"], entry["key"]): entry for entry in bulk_body["items"]}
    assert by_key[("inventory", "default_lead_time_days")]["version"] == 3
    assert by_key[("inventory", "default_lead_time_days")]["value"] == 10
    assert by_key[("wms", "pick_sequence")]["version"] == 1
    assert by_key[("wms", "pick_sequence")]["value"] == "FIFO"

    audits_before_bulk_stale = await _audit_count(
        db_session, actor["tenant_id"], resource_type="tenant_setting", action="tenant_setting.updated"
    )
    stale_bulk = await app_client.patch(
        base,
        json={"settings": [{"namespace": "wms", "key": "pick_sequence", "value": "LIFO", "value_type": "STRING"}]},
        headers=_headers(actor, '"3"'),
    )
    _assert_stale(stale_bulk, resource="tenant_settings", expected=3, current=4)
    assert await _audit_count(
        db_session, actor["tenant_id"], resource_type="tenant_setting", action="tenant_setting.updated"
    ) == audits_before_bulk_stale
    after_stale_bulk = await app_client.get(base, headers=actor["headers"])
    assert after_stale_bulk.json()["version"] == 4
    wms = next(e for e in after_stale_bulk.json()["items"] if e["key"] == "pick_sequence")
    assert wms["value"] == "FIFO" and wms["version"] == 1

    for bad in ("bad", "0", "-1", '"4'):
        response = await app_client.patch(
            base,
            json={"settings": [{"namespace": "wms", "key": "pick_sequence", "value": "X", "value_type": "STRING"}]},
            headers=_headers(actor, bad),
        )
        _assert_precondition_invalid(response)

    # A single-key write advances the aggregate anchor, making an older bulk token stale.
    single_again = await app_client.patch(
        key_path,
        json={"value": 11, "value_type": "NUMBER"},
        headers=_headers(actor, '"3"'),
    )
    assert single_again.status_code == 200, single_again.text
    assert single_again.json()["version"] == 4
    list_after_single = await app_client.get(base, headers=actor["headers"])
    assert list_after_single.json()["version"] == 5
    bulk_stale_after_single = await app_client.patch(
        base,
        json={"settings": [{"namespace": "wms", "key": "pick_sequence", "value": "LIFO", "value_type": "STRING"}]},
        headers=_headers(actor, '"4"'),
    )
    _assert_stale(bulk_stale_after_single, resource="tenant_settings", expected=4, current=5)

    # Creating an absent single key with If-Match is stale (implicit row version 0).
    absent_path = f"{base}/wms/another_setting"
    absent_stale = await app_client.put(
        absent_path, json={"value": 1, "value_type": "NUMBER"}, headers=_headers(actor, '"1"')
    )
    _assert_stale(absent_stale, resource="tenant_setting", expected=1, current=0)

    # Reserved anchor row is hidden from list responses and rejected for direct writes.
    assert all(
        not (entry["namespace"] == "platform" and entry["key"] == "tenant_settings.__version")
        for entry in list_after_single.json()["items"]
    )
    platform_list = await app_client.get(base, params={"namespace": "platform"}, headers=actor["headers"])
    assert platform_list.json()["items"] == []
    reserved = await app_client.patch(
        f"{base}/platform/tenant_settings.__version",
        json={"value": 1, "value_type": "NUMBER"},
        headers=actor["headers"],
    )
    assert reserved.status_code == 422, reserved.text
    assert reserved.json()["code"] == "SETTING_KEY_RESERVED"
    reserved_bulk = await app_client.patch(
        base,
        json={
            "settings": [
                {"namespace": "platform", "key": "tenant_settings.__version", "value": 1, "value_type": "NUMBER"}
            ]
        },
        headers=actor["headers"],
    )
    assert reserved_bulk.status_code == 422, reserved_bulk.text
    assert reserved_bulk.json()["code"] == "SETTING_KEY_RESERVED"

    # Absent header preserves the legacy unconditional path (anchor still advances).
    legacy_bulk = await app_client.patch(
        base,
        json={"settings": [{"namespace": "wms", "key": "pick_sequence", "value": "LIFO", "value_type": "STRING"}]},
        headers=actor["headers"],
    )
    assert legacy_bulk.status_code == 200, legacy_bulk.text
    assert legacy_bulk.json()["version"] == 6


async def test_tenant_settings_bulk_if_match_implicit_anchor(app_client: Any, db_session: Any) -> None:
    """Before the anchor row exists, the aggregate version is the implicit 1; a stale bulk write
    must not materialise the anchor or write any setting/audit row."""
    actor = await _actor(db_session, "IM-ANC")
    base = "/api/v1/admin/tenant-settings"
    initial = await app_client.get(base, headers=actor["headers"])
    assert initial.status_code == 200, initial.text
    assert initial.json()["version"] == 1
    assert initial.headers["etag"] == '"1"'

    def anchor_stmt() -> Any:
        return select(func.count()).select_from(p.tenant_settings).where(
            p.tenant_settings.c.tenant_id == actor["tenant_id"],
            p.tenant_settings.c.namespace == "platform",
            p.tenant_settings.c.key == "tenant_settings.__version",
        )

    stale = await app_client.patch(
        base,
        json={"settings": [{"namespace": "inventory", "key": "default_lead_time_days", "value": 5, "value_type": "NUMBER"}]},
        headers=_headers(actor, '"2"'),
    )
    _assert_stale(stale, resource="tenant_settings", expected=2, current=1)
    assert int((await db_session.execute(anchor_stmt())).scalar_one()) == 0
    assert await _audit_count(
        db_session, actor["tenant_id"], resource_type="tenant_setting", action="tenant_setting.updated"
    ) == 0

    first = await app_client.patch(
        base,
        json={"settings": [{"namespace": "inventory", "key": "default_lead_time_days", "value": 5, "value_type": "NUMBER"}]},
        headers=_headers(actor, initial.headers["etag"]),
    )
    assert first.status_code == 200, first.text
    assert first.json()["version"] == 2
    assert first.json()["items"][0]["version"] == 1
    after = await app_client.get(base, headers=actor["headers"])
    assert after.json()["version"] == 2
    assert after.headers["etag"] == '"2"'
    assert int((await db_session.execute(anchor_stmt())).scalar_one()) == 1
