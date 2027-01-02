"""Build the checklist from the purchase commitment, never from client verdicts or today's catalog."""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from uuid import UUID, uuid4

from sqlalchemy import func, insert, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.composition.receiving_engineering import compatible, freeze_engineering
from app.composition.receiving_quality import cancel_open_incoming, freeze_plan, inspection_status, start_incoming
from app.modules.procurement.errors import (
    InvalidStateTransition,
    NotFound,
    ProcurementError,
    StaleVersion,
    ValidationFailed,
)
from app.modules.procurement.evidence_models import EvidenceInput, RequirementChecks
from app.modules.procurement.tables import item_receipt, metadata

evidence = metadata.tables["procurement.receipt_check"]


async def freeze_checks(db: AsyncSession, tenant_id: UUID, item_id: UUID, data: RequirementChecks) -> dict:
    tenant_id, item_id = UUID(str(tenant_id)), UUID(str(item_id))
    policy = await freeze_engineering(db, tenant_id, item_id, data)
    if data.inspection_plan_id:
        policy["inspection"] = await freeze_plan(db, tenant_id, item_id, data.inspection_plan_id)
    return policy


async def _receipt(db: AsyncSession, tenant_id: UUID, receipt_id: UUID, *, lock: bool = False) -> dict:
    from app.modules.procurement.receiving_policy import controlled_lines
    from app.modules.procurement.service import ProcurementService

    if lock:
        await db.execute(
            select(item_receipt.c.id)
            .where(
                item_receipt.c.tenant_id == tenant_id,
                item_receipt.c.id == receipt_id,
            )
            .with_for_update()
        )
    receipt = await ProcurementService(db, tenant_id).get_receipt(receipt_id)
    po = receipt["purchase_order_id"]
    policies = await controlled_lines(db, tenant_id, po) if po else {}
    receipt["lines"] = [line for line in receipt["lines"] if line["purchase_order_line_id"] in policies]
    for line in receipt["lines"]:
        line["policy"] = policies[line["purchase_order_line_id"]]
        if line["policy"]["item_id"] != line["item_id"]:
            raise ValidationFailed("receipt item must match its purchase commitment")
    return receipt


def _requirements(line: dict, detail: dict) -> dict[str, dict]:
    policy = line["policy"]
    scope = "DETAIL" if detail else "LINE"
    expected = {"OBSERVATION:" + c["key"]: c for c in policy["checks"] if c["scope"] == scope}
    if detail:
        expected.update({"INSTALLED:" + p["slot"]: p for p in policy["components"]})
    else:
        expected.update({"CERTIFICATE:" + key: {"key": key} for key in policy["certificates"]})
    if policy["inspection_plan_id"] and bool(detail) == (policy["tracking"] != "NONE"):
        expected["INSPECTION:incoming"] = {"plan_id": policy["inspection_plan_id"]}
    return expected


def _scopes(line: dict) -> list[dict]:
    policy = line["policy"]
    if (policy["tracking"] != "NONE" or any(c["scope"] == "DETAIL" for c in policy["checks"])) and not line["details"]:
        raise ValidationFailed("this receipt needs inventory details")
    if policy["components"] and any(not d["serial_id"] or Decimal(d["qty_received"]) != 1 for d in line["details"]):
        raise ValidationFailed("installed parts require an individual numbered parent")
    return [{}, *line["details"]]


def _matches(kind: str, expected: dict, observed: dict, today: date) -> bool:
    if kind == "INSTALLED":
        return (
            observed["item_id"] == expected["item_id"]
            and Decimal(observed["quantity"]) == Decimal(expected["quantity"])
            and (not expected["require_serial"] or bool(observed["serial"]))
        )
    if kind == "CERTIFICATE":
        return date.fromisoformat(observed["valid_until"]) >= today
    if observed["unit"] != expected["unit"]:
        return False
    if expected["expected"] is not None:
        return observed["value"] == expected["expected"]
    try:
        value = Decimal(observed["value"])
        return (
            value.is_finite()
            and (expected["minimum"] is None or Decimal(expected["minimum"]) <= value)
            and (expected["maximum"] is None or value <= Decimal(expected["maximum"]))
        )
    except InvalidOperation:
        return False


def _active(tenant_id: UUID, receipt_id: UUID):
    return (evidence.c.tenant_id == tenant_id, evidence.c.item_receipt_id == receipt_id, evidence.c.ended_at.is_(None))


async def _state(db: AsyncSession, tenant_id: UUID, receipt: dict, *, lock: bool = False) -> dict:
    checks: list[dict] = []
    active = {}
    if receipt["lines"]:
        rows = await db.execute(select(evidence).where(*_active(tenant_id, receipt["id"])))
        active = {(str(r.item_receipt_line_id), str(r.item_receipt_detail_id), r.check_key): r for r in rows}
    for line in receipt["lines"]:
        policy = line["policy"]
        today = date.today()
        if policy["certificates"] and receipt["status"] != "POSTED":
            today = await db.scalar(
                text("""
                SELECT (CURRENT_TIMESTAMP AT TIME ZONE timezone)::date FROM traceability.location
                WHERE tenant_id=:t AND id=:l
            """),
                {"t": tenant_id, "l": line["location_id"] or receipt["location_id"]},
            )
            if today is None:
                raise ValidationFailed("certificate review requires a receiving location")
        for detail in _scopes(line):
            scope = {
                "line_id": line["id"],
                "detail_id": detail.get("id"),
                "serial_id": detail.get("serial_id"),
                "lot_id": detail.get("lot_id"),
            }
            parts = []
            for key, expected in _requirements(line, detail).items():
                kind, name = key.split(":", 1)
                row = active.get((line["id"], str(detail.get("id")), key))
                check = {**scope, "kind": kind, "key": name, "expected": expected, "status": "MISSING"}
                if row:
                    check["evidence_id"] = str(row.id)
                    if kind == "INSPECTION":
                        check["inspection_id"] = row.observed["inspection_id"]
                        check["status"] = await inspection_status(
                            db, tenant_id, receipt, line, detail, check["inspection_id"], lock=lock
                        )
                    else:
                        if kind == "INSTALLED":
                            parts.append(row.observed)
                        if kind != "CERTIFICATE":
                            check["observed"] = row.observed
                        # A certificate that expires later does not undo a posted decision.
                        accepted = kind == "CERTIFICATE" and receipt["status"] == "POSTED"
                        check["status"] = (
                            "PASSED" if accepted or _matches(kind, expected, row.observed, today) else "FAILED"
                        )
                checks.append(check)
            if parts and len(parts) == len(policy["components"]):
                checks.append(
                    {
                        **scope,
                        "kind": "COMPATIBILITY",
                        "key": "configuration",
                        "status": "PASSED" if compatible(policy["engineering"], parts) else "FAILED",
                    }
                )
    return {
        "receipt_id": receipt["id"],
        "version": receipt["version"],
        "checks": checks,
        "accepted": receipt["status"] not in ("REVERSED", "VOID") and all(c["status"] == "PASSED" for c in checks),
    }


async def read_checks(db: AsyncSession, tenant_id: UUID | str, receipt_id: UUID | str) -> dict:
    tenant_id, receipt_id = UUID(str(tenant_id)), UUID(str(receipt_id))
    return await _state(db, tenant_id, await _receipt(db, tenant_id, receipt_id))


async def _append(
    db: AsyncSession, tenant_id: UUID, actor_id: UUID, receipt: dict, line: dict, detail: dict, key: str, observed: dict
) -> None:
    values = dict(
        id=uuid4(),
        tenant_id=tenant_id,
        actor_id=actor_id,
        item_receipt_id=receipt["id"],
        item_receipt_line_id=line["id"],
        item_receipt_detail_id=detail.get("id"),
        check_key=key,
        observed=observed,
    )
    if key.startswith("INSTALLED:"):
        if observed["item_id"] == line["item_id"] or not await db.scalar(
            text("""
            SELECT is_active FROM item_master.item WHERE tenant_id=:t AND id=:i
        """),
            {"t": tenant_id, "i": observed["item_id"]},
        ):
            raise ValidationFailed("choose an active component from the same tenant, distinct from its parent")
        values.update(
            parent_serial_id=detail["serial_id"],
            vendor_id=receipt["vendor_id"],
            child_serial=observed["serial"],
            component_item_id=observed["item_id"],
        )
    await db.execute(insert(evidence).values(**values))


async def initialize_checks(
    db: AsyncSession, tenant_id: UUID | str, receipt_id: UUID | str, actor_id: UUID | str | None
) -> None:
    tenant_id, receipt_id = UUID(str(tenant_id)), UUID(str(receipt_id))
    receipt = await _receipt(db, tenant_id, receipt_id, lock=True)
    for line in receipt["lines"]:
        for detail in _scopes(line):
            if "INSPECTION:incoming" in _requirements(line, detail):
                if actor_id is None:
                    raise ValidationFailed("incoming inspections require a receiving actor")
                actor_id = UUID(str(actor_id))
                inspection = await start_incoming(db, tenant_id, actor_id, receipt, line, detail)
                await _append(
                    db, tenant_id, actor_id, receipt, line, detail, "INSPECTION:incoming", {"inspection_id": inspection}
                )


async def record_checks(
    db: AsyncSession, tenant_id: UUID | str, receipt_id: UUID | str, actor_id: UUID | str, data: EvidenceInput
) -> dict:
    from app.modules.procurement.service import ProcurementService

    tenant_id, receipt_id, actor_id = UUID(str(tenant_id)), UUID(str(receipt_id)), UUID(str(actor_id))
    receipt = await _receipt(db, tenant_id, receipt_id, lock=True)
    if receipt["status"] not in {"DRAFT", "PENDING_POSTING"}:
        raise InvalidStateTransition("evidence can only be recorded on an unposted receipt")
    if receipt["version"] != data.version:
        raise StaleVersion("reload the current receipt checks")
    line = next((row for row in receipt["lines"] if row["id"] == str(data.line_id)), None)
    if line is None:
        raise NotFound("controlled receipt line not found")
    detail = next((d for d in _scopes(line) if str(d.get("id")) == str(data.detail_id)), None)
    if detail is None:
        raise NotFound("receipt detail not found on this line")
    expected = _requirements(line, detail)
    entries = [
        *[("OBSERVATION:" + o.key, o.model_dump(mode="json")) for o in data.observations],
        *[("CERTIFICATE:" + c.key, c.model_dump(mode="json")) for c in data.certificates],
        *[("INSTALLED:" + p.slot, p.model_dump(mode="json")) for p in data.installed],
    ]
    if data.reinspect:
        entries.append(("INSPECTION:incoming", {}))
    keys = {key for key, _ in entries}
    if len(keys) != len(entries) or not keys.issubset(expected):
        raise ValidationFailed("submit each requested check once at its assigned receipt scope")
    if data.reinspect:
        state = await _state(db, tenant_id, receipt, lock=True)
        if not any(
            c["line_id"] == line["id"]
            and c["detail_id"] == detail.get("id")
            and c["kind"] == "INSPECTION"
            and c["status"] == "FAILED"
            for c in state["checks"]
        ):
            raise InvalidStateTransition("only a failed incoming inspection can be repeated")
    try:
        async with db.begin_nested():
            await db.execute(
                update(evidence)
                .where(
                    *_active(tenant_id, receipt_id),
                    evidence.c.item_receipt_line_id == data.line_id,
                    evidence.c.item_receipt_detail_id == data.detail_id,
                    evidence.c.check_key.in_(keys),
                )
                .values(ended_at=func.now())
            )
            for key, observed in entries:
                if key == "INSPECTION:incoming":
                    observed["inspection_id"] = await start_incoming(db, tenant_id, actor_id, receipt, line, detail)
                await _append(db, tenant_id, actor_id, receipt, line, detail, key, observed)
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) != "23505":
            raise
        raise ProcurementError("installed part or slot already assigned", code="INSTALLED_PART_CONFLICT") from exc
    await db.execute(
        update(item_receipt)
        .where(item_receipt.c.tenant_id == tenant_id, item_receipt.c.id == receipt_id)
        .values(version=data.version + 1, updated_at=func.now(), updated_by=actor_id)
    )
    await ProcurementService(db, tenant_id)._audit(
        "receipt.checks.recorded",
        "procurement.item_receipt",
        receipt_id,
        {"line_id": str(data.line_id), "keys": sorted(keys)},
        actor_id,
    )
    receipt["version"] += 1
    return await _state(db, tenant_id, receipt)


async def require_acceptance(
    db: AsyncSession, tenant_id: UUID | str, receipt_id: UUID | str, actor_id: UUID | str | None
) -> None:
    tenant_id, receipt_id = UUID(str(tenant_id)), UUID(str(receipt_id))
    receipt = await _receipt(db, tenant_id, receipt_id, lock=True)
    if not receipt["lines"]:
        return
    state = await _state(db, tenant_id, receipt, lock=True)
    if not state["accepted"]:
        raise ProcurementError(
            "complete or correct the outstanding receipt checks",
            code="RECEIPT_CHECKS_PENDING",
            details={
                "checks": [
                    {k: c[k] for k in ("line_id", "detail_id", "kind", "key", "status")}
                    for c in state["checks"]
                    if c["status"] != "PASSED"
                ]
            },
        )


async def reverse_evidence(
    db: AsyncSession, tenant_id: UUID | str, receipt_id: UUID | str, actor_id: UUID | str | None
) -> None:
    tenant_id, receipt_id = UUID(str(tenant_id)), UUID(str(receipt_id))
    ended = await db.execute(
        update(evidence)
        .where(*_active(tenant_id, receipt_id))
        .values(ended_at=func.now())
        .returning(evidence.c.check_key, evidence.c.observed)
    )
    for row in ended:
        if row.check_key == "INSPECTION:incoming":
            await cancel_open_incoming(db, tenant_id, actor_id, receipt_id, row.observed["inspection_id"])
