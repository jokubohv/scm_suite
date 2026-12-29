"""Developer/test seeding helper for FS-14 extensions integration & invariant suites."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import insert, text

from app.api.deps import token_service
from app.core.models.platform import app_user, approval_definition, role, tenant, user_identity, user_role
from app.modules.extensions.service import ExtensionService

EXTENSION_SCOPES = frozenset(
    {
        "extensions.read",
        "extensions.warranty.write",
        "extensions.claims.write",
        "extensions.customerpart.write",
        "extensions.upc.write",
        "platform.flag.manage",
        "warranty.manage",
        "warranty.claim.manage",
        "upc.manage",
        "upc.batch_assign",
        "customerpart.manage",
        "items.read",
        "items.update",
        "items.barcode.manage",
    }
)


def _token(identity_id: uuid.UUID, app_user_id: uuid.UUID, tenant_id: uuid.UUID) -> str:
    token, _ = token_service().issue_access_token(
        identity_id=str(identity_id),
        app_user_id=str(app_user_id),
        tenant_id=str(tenant_id),
        token_version=0,
        scopes=EXTENSION_SCOPES,
    )
    return token


def _token_with_scopes(
    identity_id: uuid.UUID, app_user_id: uuid.UUID, tenant_id: uuid.UUID
) -> str:
    """Token carrying the approval-action scope in addition to extension scopes (test approvers)."""
    token, _ = token_service().issue_access_token(
        identity_id=str(identity_id),
        app_user_id=str(app_user_id),
        tenant_id=str(tenant_id),
        token_version=0,
        scopes=EXTENSION_SCOPES | frozenset({"platform.approval.act"}),
    )
    return token


async def seed_extensions_world(session: Any, *, code_prefix: str = "EXT") -> dict[str, Any]:
    from app.modules.item_master.service import ItemMasterService
    from app.modules.procurement.service import ProcurementService
    from app.modules.traceability.tables import location

    tenant_id = uuid.uuid4()
    identity_id, user_id = uuid.uuid4(), uuid.uuid4()
    await session.execute(
        insert(tenant).values(
            id=tenant_id,
            tenant_id=tenant_id,
            code=f"{code_prefix}{uuid.uuid4().hex[:6].upper()}",
            name="Extensions Test Tenant",
            status="ACTIVE",
            base_currency_code="USD",
        )
    )
    await session.execute(
        insert(user_identity).values(
            id=identity_id,
            email=f"ext-{uuid.uuid4().hex[:8]}@test.local",
            display_name="Extensions Tester",
            status="ACTIVE",
        )
    )
    await session.execute(
        insert(app_user).values(
            id=user_id,
            tenant_id=tenant_id,
            identity_id=identity_id,
            email=f"ext-{uuid.uuid4().hex[:8]}@test.local",
            status="ACTIVE",
            membership_status="ACTIVE",
            token_version=0,
        )
    )
    # BUG-026: independent approver (admin role) + default WARRANTY_CLAIM_OVERRIDE definition so the
    # FS-00 approval flow can be exercised end-to-end (requester != approver SoD).
    approver_identity_id, approver_id = uuid.uuid4(), uuid.uuid4()
    await session.execute(
        insert(user_identity).values(
            id=approver_identity_id,
            email=f"ext-approver-{approver_identity_id.hex[:8]}@test.local",
            display_name="Extensions Approver",
            status="ACTIVE",
        )
    )
    await session.execute(
        insert(app_user).values(
            id=approver_id,
            tenant_id=tenant_id,
            identity_id=approver_identity_id,
            email=f"ext-approver-{approver_identity_id.hex[:8]}@test.local",
            status="ACTIVE",
            membership_status="ACTIVE",
            token_version=0,
        )
    )
    admin_role_id = uuid.uuid4()
    await session.execute(
        insert(role).values(
            id=admin_role_id, tenant_id=tenant_id, code="admin", name="Administrator",
            is_system=False, is_template=False, is_editable=True,
        )
    )
    for member_id in (user_id, approver_id):
        await session.execute(
            insert(user_role).values(tenant_id=tenant_id, user_id=member_id, role_id=admin_role_id)
        )
    await session.execute(
        insert(approval_definition).values(
            id=uuid.uuid4(), tenant_id=tenant_id, document_type="WARRANTY_CLAIM_OVERRIDE",
            name="Default warranty claim override approval", condition={},
            steps=[{
                "step": 1, "name": "Warranty claim override approval", "mode": "SEQUENTIAL",
                "roles": ["admin"], "required_approvals": 1,
            }],
            is_enabled=True, priority=100,
        )
    )
    for flag_key in ("extensions.registry.enabled", "extensions.upc.auto_assign", "procurement.p2p.enabled"):
        await session.execute(
            text(
                "INSERT INTO platform.feature_flag (id, tenant_id, flag_key, is_enabled, source) VALUES (:id,:t,:f,true,'TEST') ON CONFLICT (tenant_id, flag_key) DO UPDATE SET is_enabled=true"
            ),
            {"id": uuid.uuid4(), "t": tenant_id, "f": flag_key},
        )
    await session.execute(
        text(
            "INSERT INTO platform.tenant_setting (id, tenant_id, namespace, key, value, value_type, is_default) VALUES (:id,:t,'inventory','extensions.upc.company_prefix','\"123456\"'::jsonb,'string',false) ON CONFLICT (tenant_id, namespace, key) DO UPDATE SET value='\"123456\"'::jsonb"
        ),
        {"id": uuid.uuid4(), "t": tenant_id},
    )
    # Legacy string-encoded extension settings (as provisioned before the typed-reader fix): the
    # boolean ``"false"`` values must still be interpreted as False (BUG-027).
    for key, raw, value_type in (
        ("extensions.upc.auto_assign", '"false"', "boolean"),
        ("extensions.upc.auto_assign_batch_limit", '"1000"', "number"),
        ("extensions.claims.allow_unregistered", '"false"', "boolean"),
        ("extensions.claims.override_requires_approval", '"true"', "boolean"),
        ("extensions.warranty.default_duration_months", '"12"', "number"),
    ):
        await session.execute(
            text(
                "INSERT INTO platform.tenant_setting (id, tenant_id, namespace, key, value, value_type, is_default) "
                "VALUES (:id, :t, 'inventory', :k, CAST(:v AS jsonb), :vt, true) "
                "ON CONFLICT (tenant_id, namespace, key) DO UPDATE SET value = CAST(:v AS jsonb)"
            ),
            {"id": uuid.uuid4(), "t": tenant_id, "k": key, "v": raw, "vt": value_type},
        )
    location_id = uuid.uuid4()
    await session.execute(
        insert(location).values(
            id=location_id,
            tenant_id=tenant_id,
            code=f"{code_prefix}-WH",
            name="WH",
            location_type="WAREHOUSE",
            is_bins_enabled=False,
            is_statuses_enabled=False,
            is_consignment_allowed=False,
            allow_commit_from_non_available=False,
            timezone="UTC",
            is_unallocated=False,
            is_inactive=False,
        )
    )
    item_service = ItemMasterService(session, tenant_id)
    item = await item_service.create_item(
        {
            "item_number": f"{code_prefix}-ITEM-{uuid.uuid4().hex[:8]}",
            "display_name": "Warranty Item",
            "item_type_code": "INVENTORY",
            "inventory": {"initial_cost": "5"},
        }
    )
    serialized = await item_service.create_item(
        {
            "item_number": f"{code_prefix}-SER-{uuid.uuid4().hex[:8]}",
            "display_name": "Serialized Item",
            "item_type_code": "SERIALIZED",
            "inventory": {"initial_cost": "5"},
        }
    )
    # Own serial row for the serialized item (BUG-001: serialized warranty paths validate
    # ``traceability.serial_number``); created directly in the registry table for test seeding.
    serial_id = uuid.uuid4()
    await session.execute(
        text(
            "INSERT INTO traceability.serial_number "
            "(id, tenant_id, item_id, serial_number, state, ownership, created_at, updated_at, version) "
            "VALUES (:id, :t, :item, :sn, 'AVAILABLE', 'OWNED', now(), now(), 1)"
        ),
        {
            "id": serial_id,
            "t": tenant_id,
            "item": uuid.UUID(str(serialized["id"])),
            "sn": f"{code_prefix}-SN-{uuid.uuid4().hex[:10].upper()}",
        },
    )
    assembly = await item_service.create_item(
        {
            "item_number": f"{code_prefix}-ASM-{uuid.uuid4().hex[:8]}",
            "display_name": "Assembly Item",
            "item_type_code": "ASSEMBLY",
        }
    )
    vendor = await ProcurementService(session, tenant_id).create_vendor(
        {
            "vendor_number": f"EV-{uuid.uuid4().hex[:8].upper()}",
            "name": f"Ext Vendor {uuid.uuid4().hex[:8]}",
            "currency_code": "USD",
        },
        actor_id=str(user_id),
    )
    return {
        "tenant_id": tenant_id,
        "identity_id": identity_id,
        "app_user_id": user_id,
        "approver_identity_id": approver_identity_id,
        "approver_id": approver_id,
        "item_id": uuid.UUID(item["id"]),
        "serialized_item_id": uuid.UUID(serialized["id"]),
        "serial_id": serial_id,
        "assembly_item_id": uuid.UUID(assembly["id"]),
        "location_id": location_id,
        "vendor_id": uuid.UUID(vendor["id"]),
        "headers": {"Authorization": f"Bearer {_token(identity_id, user_id, tenant_id)}"},
        "approver_headers": {
            "Authorization": f"Bearer {_token_with_scopes(approver_identity_id, approver_id, tenant_id)}"
        },
        "requester_approval_headers": {
            "Authorization": f"Bearer {_token_with_scopes(identity_id, user_id, tenant_id)}"
        },
        "scopes": EXTENSION_SCOPES,
        "service": ExtensionService(session, tenant_id),
    }
