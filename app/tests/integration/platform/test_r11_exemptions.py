"""R-11 exemption probes for FS-00 platform on the canonical app.

Every mutating API write requires ``Idempotency-Key`` except the published exemptions:
read-only POST commands, auth/session lifecycle, MCP, single-use invitation acceptance and
pre-tenant operator bootstrap. These probes explicitly opt out of the harness' default key
injection (``X-Test-Omit-Idempotency-Key``) to prove the exempt operations still behave as before.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from app.api import deps
from app.core.config import get_settings
from app.core.models.platform import tenant_invitation, tenant_sso_connection
from app.tests.integration.platform.support import (
    SSO_SCOPES,
    TEST_PASSWORD,
    create_identity,
    create_invitation,
    create_membership,
    create_role,
    create_sso_connection,
    create_tenant,
    seed_admin_tenant,
)

pytestmark = pytest.mark.integration

_OMIT = "X-Test-Omit-Idempotency-Key"


async def test_auth_login_refresh_logout_without_idempotency_key(app_client, db_session) -> None:
    tenant_id = await create_tenant(db_session, code="R11-LOGIN")
    identity_id = await create_identity(db_session, email="login@r11-login.example")
    await create_membership(
        db_session, tenant_id=tenant_id, identity_id=identity_id, email="login@r11-login.example"
    )

    login = await app_client.post(
        "/api/v1/auth/login",
        json={"email": "login@r11-login.example", "password": TEST_PASSWORD},
        headers={_OMIT: "1"},
    )
    assert login.status_code == 200, login.text
    tokens = login.json()
    assert tokens["token_type"] == "Bearer" and tokens["access_token"] and tokens["refresh_token"]
    assert tokens["tenant"]["code"] == "R11-LOGIN"

    refreshed = await app_client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": tokens["refresh_token"]},
        headers={_OMIT: "1"},
    )
    assert refreshed.status_code == 200, refreshed.text
    new_tokens = refreshed.json()
    assert new_tokens["refresh_token"] != tokens["refresh_token"]

    logout = await app_client.post(
        "/api/v1/auth/logout",
        json={"refresh_token": new_tokens["refresh_token"]},
        headers={_OMIT: "1", "Authorization": f"Bearer {new_tokens['access_token']}"},
    )
    assert logout.status_code == 204, logout.text
    revoked = await app_client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": new_tokens["refresh_token"]},
        headers={_OMIT: "1"},
    )
    assert revoked.status_code == 401 and revoked.json()["code"] == "SESSION_REVOKED"


async def test_auth_select_and_switch_tenant_without_idempotency_key(app_client, db_session) -> None:
    first = await create_tenant(db_session, code="R11-SEL-A")
    second = await create_tenant(db_session, code="R11-SEL-B")
    identity_id = await create_identity(db_session, email="multi@r11-sel.example")
    await create_membership(
        db_session, tenant_id=first, identity_id=identity_id, email="multi@r11-sel.example"
    )
    await create_membership(
        db_session, tenant_id=second, identity_id=identity_id, email="multi@r11-sel.example"
    )

    login = await app_client.post(
        "/api/v1/auth/login",
        json={"email": "multi@r11-sel.example", "password": TEST_PASSWORD},
        headers={_OMIT: "1"},
    )
    assert login.status_code == 200, login.text
    selection = login.json()
    assert selection["status"] == "TENANT_SELECTION_REQUIRED"

    chosen = await app_client.post(
        "/api/v1/auth/select-tenant",
        json={"selection_token": selection["selection_token"], "tenant_id": str(second)},
        headers={_OMIT: "1"},
    )
    assert chosen.status_code == 200, chosen.text
    pair = chosen.json()
    assert pair["tenant"]["code"] == "R11-SEL-B"

    switched = await app_client.post(
        "/api/v1/auth/switch-tenant",
        json={"tenant_id": str(first)},
        headers={_OMIT: "1", "Authorization": f"Bearer {pair['access_token']}"},
    )
    assert switched.status_code == 200, switched.text
    assert switched.json()["tenant"]["code"] == "R11-SEL-A"


async def test_invitation_accept_without_idempotency_key_behaves_as_before(app_client, db_session) -> None:
    admin = await seed_admin_tenant(db_session, code="R11-INV")
    role_id = await create_role(db_session, tenant_id=admin["tenant_id"], code="r11_invitee", scopes=("items.read",))
    invitation_id = await create_invitation(
        db_session,
        tenant_id=admin["tenant_id"],
        email="invitee@r11-invite.example",
        invited_by=admin["app_user_id"],
        role_ids=(role_id,),
        raw_token="r11-exempt-invitation-token",
    )

    accepted = await app_client.post(
        "/api/v1/admin/invitations/r11-exempt-invitation-token/accept",
        json={"password": TEST_PASSWORD, "display_name": "R11 Invitee"},
        headers={_OMIT: "1"},
    )
    assert accepted.status_code == 201, accepted.text
    body = accepted.json()
    assert body["tenant_id"] == str(admin["tenant_id"])
    assert body["token_type"] == "Bearer" and body["access_token"]
    status = (
        await db_session.execute(select(tenant_invitation.c.status).where(tenant_invitation.c.id == invitation_id))
    ).scalar_one()
    assert status == "ACCEPTED"

    # Single-use semantics are unchanged: replaying the token is rejected, not idempotent.
    reused = await app_client.post(
        "/api/v1/admin/invitations/r11-exempt-invitation-token/accept",
        json={"password": TEST_PASSWORD},
        headers={_OMIT: "1"},
    )
    assert reused.status_code == 409 and reused.json()["code"] == "INVITATION_ALREADY_USED"


async def test_sso_connection_test_requires_idempotency_key(app_client, db_session) -> None:
    """``POST /admin/sso-connections/{id}/test`` mutates the connection + audit/outbox, so it requires a key.

    Review 22 MAJOR-1: this endpoint was initially exempted as "read-only", but it updates
    ``status``/``last_tested_at``/``last_error``/``version`` and emits events. It now goes through the
    shared guard: missing -> 400, replay returns the stored response without a second mutation,
    reused key with a different body -> 409.
    """

    admin = await seed_admin_tenant(db_session, code="R11-SSO", scopes=tuple(SSO_SCOPES))
    connection = await create_sso_connection(app_client, admin["headers"], email_domains=["r11-sso.example"])
    path = f"/api/v1/admin/sso-connections/{connection['id']}/test"
    missing = await app_client.post(path, headers={**admin["headers"], _OMIT: "1"})
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = uuid4().hex
    first = await app_client.post(path, headers={**admin["headers"], "Idempotency-Key": key})
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["status"] == "ACTIVE" and body["last_tested_at"]
    first_version = (
        await db_session.execute(
            select(tenant_sso_connection.c.version).where(tenant_sso_connection.c.id == connection["id"])
        )
    ).scalar_one()
    assert first_version == 2, "the first test call must bump the connection version once"

    replay = await app_client.post(path, headers={**admin["headers"], "Idempotency-Key": key})
    assert replay.status_code == 200, replay.text
    assert replay.json() == body
    replay_version = (
        await db_session.execute(
            select(tenant_sso_connection.c.version).where(tenant_sso_connection.c.id == connection["id"])
        )
    ).scalar_one()
    assert replay_version == first_version, "replay must not mutate/version-bump the connection again"

    conflict = await app_client.post(
        path, json={"force": True}, headers={**admin["headers"], "Idempotency-Key": key}
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


async def test_pre_tenant_bootstrap_without_idempotency_key(platform_app, app_client, db_session, monkeypatch) -> None:
    """Pre-tenant operator bootstrap endpoints remain exempt from Idempotency-Key."""

    token = "r11-bootstrap-exempt-" + uuid4().hex + uuid4().hex
    suffix = uuid4().hex[:8].upper()
    code = f"R11B{suffix[:4]}"
    admin_email = f"admin-{suffix.lower()}@r11-bootstrap.example"
    second_email = f"user-{suffix.lower()}@r11-bootstrap.example"
    with monkeypatch.context() as patch:
        patch.setenv("SUPER_ADMIN_TOKEN", token)
        get_settings.cache_clear()
        deps._settings.cache_clear()
        try:
            created = await app_client.post(
                "/api/v1/bootstrap/tenants",
                json={
                    "code": code,
                    "name": "R11 Bootstrap Tenant",
                    "admin_email": admin_email,
                    "admin_password": "bootstrap-password-123",
                },
                headers={"X-Super-Admin-Token": token, _OMIT: "1"},
            )
            assert created.status_code == 201, created.text
            tenant_id = created.json()["tenant_id"]

            user = await app_client.post(
                "/api/v1/bootstrap/users",
                json={
                    "tenant_id": tenant_id,
                    "email": second_email,
                    "password": "bootstrap-password-456",
                    "role_codes": ["warehouse_operator"],
                },
                headers={"X-Super-Admin-Token": token, _OMIT: "1"},
            )
            assert user.status_code == 201, user.text
            assert user.json()["user"]["email"] == second_email
        finally:
            get_settings.cache_clear()
            deps._settings.cache_clear()
    get_settings.cache_clear()
    deps._settings.cache_clear()
