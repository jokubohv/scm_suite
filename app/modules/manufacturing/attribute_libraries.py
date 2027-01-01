"""Plan and apply tenant-private, additive attribute sets in the caller's transaction."""

from __future__ import annotations

import hashlib
import json
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import insert, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.manufacturing import tables as db
from app.modules.manufacturing.errors import NotFoundError, PolicyViolation, StaleVersion, ValidationFailed
from app.modules.manufacturing.library_catalog import (
    TEMPLATES,
    ApplyLibrary,
    AttributeSpec,
    GroupSelection,
    LibrarySelection,
    LibraryTemplate,
)
from app.modules.manufacturing.library_items import lock_libraries


def _upgrade(old: LibraryTemplate, new: LibraryTemplate) -> None:
    if new == old:
        return
    if new.version <= old.version:
        raise PolicyViolation("Provide a newer template version for a changed definition")
    # Codes are consumed by manufacturing rules. Never silently rename, drop, reinterpret
    # or constrain existing definitions. Local display policy belongs on the binding.
    fields = {(g.code, f.code): f for g in new.groups for f in g.fields}
    for group in old.groups:
        for field in group.fields:
            if fields.get((group.code, field.code)) != field:
                raise PolicyViolation("An upgrade cannot replace an existing field", details={"field": field.code})


def _merge(request: LibrarySelection, current: dict[str, Any] | None) -> tuple[LibraryTemplate, list[GroupSelection]]:
    """Selections are deltas, with a group installed on at most one root per library."""
    old = current["manifest"] if current else None
    template = TEMPLATES.get(request.code)
    if template and request.custom:
        raise PolicyViolation("Built-in library codes are reserved")
    if old and old["source"] != ("builtin" if template else "custom"):
        raise PolicyViolation("Library source conflict")
    prior = LibraryTemplate.model_validate(old["template"]) if old else None
    template = template or request.custom or prior
    if template is None:
        raise NotFoundError("Unknown library")
    if prior:
        _upgrade(prior, template)
    selected = {s["group_code"]: GroupSelection.model_validate(s) for s in old["selections"]} if old else {}
    groups = {g.code: g for g in template.groups}
    if len({s.group_code for s in request.selections}) != len(request.selections):
        raise ValidationFailed("Each group may be selected once")
    for selection in request.selections:
        key = selection.group_code
        if key not in groups or selection.overrides.keys() - {f.code for f in groups[key].fields}:
            raise ValidationFailed("Unknown group or field override")
        previous = selected.get(key)
        if previous and previous.category_id != selection.category_id:
            raise PolicyViolation("Changing an installed category would strand saved values")
        overrides = dict(previous.overrides) if previous else {}
        for code, changes in selection.overrides.items():
            if code in overrides:
                overrides[code] = overrides[code].model_copy(update=changes.model_dump(exclude_unset=True))
            else:
                overrides[code] = changes
        selected[key] = selection.model_copy(update={"overrides": overrides})
    if not selected:
        raise ValidationFailed("Select at least one group")
    return template, [selected[k] for k in sorted(selected)]


def _binding(field: AttributeSpec, selection: GroupSelection) -> dict[str, Any]:
    override = selection.overrides.get(field.code)
    required = override.is_required if override else None
    return dict(
        category_id=selection.category_id,
        group_code=selection.group_code,
        label=(override.label if override else None) or field.name,
        is_required=required if required is not None else field.is_required,
        minimum=field.minimum,
        maximum=field.maximum,
    )


class AttributeLibraries:
    def __init__(self, session: AsyncSession, tenant_id: UUID, actor_id: UUID | None):
        self.session = session
        self.tenant = tenant_id
        self.actor = actor_id

    async def revisions(self, code: str | None = None, *, current: bool = True) -> list[dict[str, Any]]:
        t = db.attribute_library
        query = select(t.c.code, t.c.revision, t.c.is_current, t.c.created_at, t.c.created_by, t.c.manifest).where(
            t.c.tenant_id == self.tenant
        )
        if code is not None:
            query = query.where(t.c.code == code)
        if current:
            query = query.where(t.c.is_current)
        rows = await self.session.execute(query.order_by(t.c.code, t.c.revision.desc()))
        return [dict(row) for row in rows.mappings()]

    async def _impact(
        self, bindings: dict[str, dict[str, Any]], fields: dict[str, AttributeSpec], *, apply: bool
    ) -> tuple[list[dict[str, Any]], int]:
        categories = sorted({v["category_id"] for v in bindings.values()})
        roots = await self.session.execute(
            text(
                "SELECT id, code, name, version FROM item_master.item_category "
                "WHERE tenant_id=:tenant AND is_active AND id=ANY(:ids) ORDER BY id" + (" FOR SHARE" if apply else "")
            ),
            dict(tenant=self.tenant, ids=categories),
        )
        matches = [dict(r) for r in roots.mappings()]
        if len(matches) != len(categories):
            raise NotFoundError("Category unavailable in this tenant")
        # One item can descend from more than one selected root. Count it once, and
        # respect any restrictions on item type without one query per item.
        types: dict[UUID, set[str]] = {i: set() for i in categories}
        unrestricted = set()
        for code, binding in bindings.items():
            cid = binding["category_id"]
            if not fields[code].applicable_item_types:
                unrestricted.add(cid)
            types[cid].update(fields[code].applicable_item_types)
        criteria = {str(k): sorted(v) if k not in unrestricted else [] for k, v in types.items()}
        count = await self.session.scalar(
            text("""
          WITH RECURSIVE tree(root,id) AS (
            SELECT id,id FROM item_master.item_category WHERE tenant_id=:tenant AND id=ANY(:ids)
            UNION
            SELECT tree.root,c.id FROM tree JOIN item_master.item_category c
              ON c.parent_id=tree.id AND c.tenant_id=:tenant
          )
          SELECT count(DISTINCT i.id) FROM tree
          JOIN item_master.item i ON i.item_category_id=tree.id AND i.tenant_id=:tenant
          JOIN item_master.item_type_definition t ON t.id=i.item_type_id AND t.tenant_id=i.tenant_id
          WHERE (CAST(:types AS jsonb)->tree.root::text)='[]'::jsonb OR
                (CAST(:types AS jsonb)->tree.root::text) ? t.code
        """),
            dict(tenant=self.tenant, ids=categories, types=json.dumps(criteria)),
        )
        return matches, int(count or 0)

    async def _plan(
        self, request: LibrarySelection, *, apply: bool = False
    ) -> tuple[dict[str, Any], dict[str, UUID], dict[str, AttributeSpec], dict[str, dict[str, Any]]]:
        rows = await self.revisions(request.code)
        current = rows[0] if rows else None
        template, selected = _merge(request, current)
        groups = {g.code: g for g in template.groups}
        manifest = {
            "source": "builtin" if request.code in TEMPLATES else "custom",
            "template": template.model_dump(mode="json"),
            "selections": [s.model_dump(mode="json") for s in selected],
        }
        fields = {f.code: f for s in selected for f in groups[s.group_code].fields}
        bindings = {f.code: _binding(f, s) for s in selected for f in groups[s.group_code].fields}
        categories, affected = await self._impact(bindings, fields, apply=apply)
        defs = db.compat_attribute_def
        links = db.attribute_binding
        libs = db.attribute_library
        # An existing freeform code may already carry values with incompatible semantics.
        # Only reuse definitions already owned by this exact installation.
        owned = (
            select(links.c.attribute_def_id)
            .join(libs, libs.c.id == links.c.library_id)
            .where(
                libs.c.tenant_id == self.tenant,
                links.c.tenant_id == self.tenant,
                libs.c.code == request.code,
                libs.c.is_current,
            )
        )
        found = await self.session.execute(
            select(defs.c.id, defs.c.code, defs.c.id.in_(owned).label("owned")).where(
                defs.c.tenant_id == self.tenant, defs.c.code.in_(fields)
            )
        )
        existing = {}
        for row in found.mappings():
            if not row["owned"]:
                raise PolicyViolation("Attribute code already in use", details={"field": row["code"]})
            existing[row["code"]] = row["id"]
        plan = {
            "code": request.code,
            "revision": current["revision"] + 1 if current else 1,
            "manifest": manifest,
            "categories": categories,
            "affected_items": affected,
            "create": sorted(fields.keys() - existing.keys()),
            "reuse": sorted(existing),
            "unchanged": bool(current and current["manifest"] == manifest),
        }
        snapshot = json.dumps([self.tenant, plan], default=str, sort_keys=True, separators=(",", ":"))
        plan["preview_token"] = hashlib.sha256(snapshot.encode()).hexdigest()
        return plan, existing, fields, bindings

    async def preview(self, request: LibrarySelection) -> dict[str, Any]:
        plan, *_ = await self._plan(request)
        return plan

    async def apply(self, request: ApplyLibrary) -> dict[str, Any]:
        await lock_libraries(self.session, self.tenant)
        plan, existing, fields, bindings = await self._plan(request, apply=True)
        if plan["preview_token"] != request.preview_token:
            raise StaleVersion("The reviewed plan changed. Preview again.")
        if plan["unchanged"]:
            raise PolicyViolation("This configuration is already installed")
        meta = dict(tenant_id=self.tenant, created_by=self.actor, updated_by=self.actor)
        lib = db.attribute_library
        library_id = uuid4()
        try:
            async with self.session.begin_nested():
                if plan["revision"] > 1:
                    await self.session.execute(
                        update(lib)
                        .where(lib.c.tenant_id == self.tenant, lib.c.code == request.code, lib.c.is_current)
                        .values(is_current=False, updated_by=self.actor, version=lib.c.version + 1)
                    )
                await self.session.execute(
                    insert(lib).values(
                        **meta, id=library_id, code=request.code, revision=plan["revision"], manifest=plan["manifest"]
                    )
                )
                new_defs = []
                for code in plan["create"]:
                    field = fields[code]
                    existing[code] = uuid4()
                    new_defs.append(
                        dict(
                            **meta,
                            id=existing[code],
                            code=code,
                            name=field.name,
                            data_type=field.data_type,
                            unit=field.unit,
                            choices=field.choices or None,
                            applicable_item_types=field.applicable_item_types,
                        )
                    )
                if new_defs:
                    await self.session.execute(insert(db.compat_attribute_def), new_defs)
                await self.session.execute(
                    insert(db.attribute_binding),
                    [
                        dict(**meta, id=uuid4(), library_id=library_id, attribute_def_id=existing[k], **v)
                        for k, v in bindings.items()
                    ],
                )
        except IntegrityError as exc:
            raise PolicyViolation("Library conflict. Check category and field definitions before retrying.") from exc
        return {
            "code": request.code,
            "revision": plan["revision"],
            "created": plan["create"],
            "reused": plan["reuse"],
            "affected_items": plan["affected_items"],
        }
