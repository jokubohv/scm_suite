#!/usr/bin/env python3
"""Validate the SCM Suite core inventory data model against the repository.

Run from the repository root:
    python3 inventory-data-model/validate_model.py [--write-report]

Checks:
  * JSON model structure, counts, unique IDs, domains, relationships, invariants, state machines;
  * every one of the 87 as-built inventory-core tables (head 0051; includes the 0037 transfer_order_stage_link and reflects the P4-1/0041 removal of costing.group_average_balance; 0042/0043 add no core tables) is mapped exactly once;
  * entity source-table references resolve to as-built metadata (except documented platform links);
  * API surface families resolve to at least one runtime OpenAPI path (normalising {params});
  * the committed ERD is the generated ERD and all core entities appear in it as appropriate;
  * the primary markdown deliverables exist and are non-empty.
"""

from __future__ import annotations

import html
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

# The validator is intentionally stand-alone except for this repo metadata read.
import importlib  # noqa: E402

import build_model  # noqa: E402

CORE_MODULES = ("item_master", "traceability", "traceability_numbered", "inventory_ledger", "costing", "counts", "consigned")
ALLOWED_KINDS = {"master", "reference", "ledger_fact", "document", "state_projection", "link"}
ALLOWED_REL_TYPES = {"one_to_many", "many_to_one", "one_to_one", "many_to_many"}
ALLOWED_ENFORCEMENT = {"fk", "fk_migration", "fk_join", "logical", "derived"}


def core_tables() -> dict[str, str]:
    found: dict[str, str] = {}
    for module in CORE_MODULES:
        md = importlib.import_module(f"app.modules.{module}.tables").metadata
        for table in md.tables.values():
            # inventory_ledger.tables exposes imported item_master/traceability metadata; keep the
            # first (owning) module attribution.
            found.setdefault(f"{table.schema}.{table.name}", module)
    return found


def runtime_paths() -> list[str] | None:
    path = REPO / "deployment" / "runtime.openapi.json"
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return sorted(data.get("paths", {}))


def surface_regex(surface: str) -> re.Pattern[str] | None:
    """Convert a model api_surface pattern to a regex over runtime paths.

    `{id}`, `{item_id}` match one path segment; a comma list `{post,reverse}` expands to any of
    those literal suffixes; trailing `*` matches descendants.
    """
    if surface.startswith("not exposed"):
        return None
    pattern = surface.strip()
    # Expand a comma-delimited action segment: /{submit,post,reverse} -> /(submit|post|reverse)
    def expand_comma(m: re.Match[str]) -> str:
        return "(?:" + "|".join(re.escape(x.strip()) for x in m.group(1).split(",")) + ")"

    pattern = re.sub(r"\{([^{}]*,[^{}]*)\}", expand_comma, pattern)
    pattern = re.sub(r"\{[^{}]+\}", "[^/]+", pattern)
    pattern = re.escape(pattern)
    # restore the expanded groups and param wildcards
    pattern = pattern.replace(r"\(\?:", "(?:").replace(r"\|", "|").replace(r"\)", ")")
    pattern = pattern.replace(r"\[\^/\]\+", "[^/]+")
    pattern = pattern.replace(r"\*", ".*")
    return re.compile("^" + pattern + "$")


def run() -> tuple[list[str], dict]:
    model = json.loads((ROOT / "inventory-data-model.json").read_text(encoding="utf-8"))
    errors: list[str] = []
    checks: dict[str, str] = {}

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks[name] = "FAIL" if not ok else "PASS"
        if not ok:
            errors.append((name + (": " + detail if detail else "")).strip())

    ents = model["entities"]
    ids = [e["id"] for e in ents]
    check("unique entity ids", len(ids) == len(set(ids)), f"duplicates={len(ids) - len(set(ids))}")
    check("entity count matches meta", len(ents) == model["meta"]["counts"]["entities"])
    check("domains count matches meta", len(model["domains"]) == model["meta"]["counts"]["domains"])
    check("all entities belong to a domain", all(e["domain"] in {d["id"] for d in model["domains"]} for e in ents))
    check("all domains have entities", all(d["entities"] for d in model["domains"]))
    check("domain entity lists match entities", sorted(x for d in model["domains"] for x in d["entities"]) == sorted(ids))
    check("entity kinds", all(e["kind"] in ALLOWED_KINDS for e in ents), str({e["kind"] for e in ents} - ALLOWED_KINDS))
    check("entity attributes", all(e["attributes"] and all(a.get("name") and a.get("type") for a in e["attributes"]) for e in ents))
    check("entity identity/purpose", all(e["identity"] and e["purpose"] for e in ents))

    rels = model["relationships"]
    check("relationship count matches meta", len(rels) == model["meta"]["counts"]["relationships"])
    check("relationship endpoints resolve", all(r["from"] in ids and r["to"] in ids for r in rels))
    check("relationship types", all(r["type"] in ALLOWED_REL_TYPES for r in rels))
    check("relationship enforcement labels", all(r["enforcement"] in ALLOWED_ENFORCEMENT for r in rels))
    check("relationship via/meaning", all(r["via"] and r["meaning"] for r in rels))
    rel_keys = [(r["from"], r["to"], r["via"]) for r in rels]
    check("relationships unique", len(rel_keys) == len(set(rel_keys)))
    fx = model.get("foreign_key_appendix") or {}
    fx_edges = fx.get("cross_entity_edges") or []
    fx_mig = fx.get("migration_only_fks") or []
    fx_pairs = {(e.get("child_entity"), e.get("parent_entity")) for e in fx_edges}
    check("foreign-key appendix present and counted", bool(fx) and len(fx_mig) == 43 and len(fx_edges) == 151 and len(fx_pairs) == 135, f"mig={len(fx_mig)} edges={len(fx_edges)} pairs={len(fx_pairs)}")
    check("foreign-key appendix entities resolve", all(e.get("child_entity") in ids and e.get("parent_entity") in ids for e in fx_edges))
    table_entity = {row["table"]: row["entity"] for row in model.get("physical_table_coverage", [])}
    check(
        "foreign-key appendix tables match entity map",
        all(e.get("child_table") in table_entity and e.get("target_table") in table_entity and table_entity[e["child_table"]] == e["child_entity"] and table_entity[e["target_table"]] == e["parent_entity"] for e in fx_edges),
    )

    invs = model["invariants"]
    check("invariant count matches meta", len(invs) == model["meta"]["counts"]["invariants"])
    check("invariant ids unique", len({i["id"] for i in invs}) == len(invs))
    check("invariants complete (name/statement/enforcement/owner)", all(i.get("statement") and i.get("enforcement") and i.get("name") and i.get("owner") for i in invs))

    sms = model["state_machines"]
    check("state machine count matches meta", len(sms) == model["meta"]["counts"]["state_machines"])
    sm_ok = True
    sm_detail = []
    for sm in sms:
        for t in sm.get("transitions", []):
            if t["from"] not in sm["states"] or t["to"] not in sm["states"]:
                sm_ok = False
                sm_detail.append(f"{sm['id']}:{t['from']}->{t['to']}")
        for a in sm.get("applies_to", []):
            if a not in ids:
                sm_ok = False
                sm_detail.append(f"{sm['id']}->{a}")
    check("state machine states/transitions resolve", sm_ok, ", ".join(sm_detail[:6]))
    # Count machines must be exact mirrors of the as-built engine transition dictionaries.
    from app.modules.counts import engine as count_engine  # noqa: E402

    def _sm_map(sm_id: str) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
        sm = next(s for s in sms if s["id"] == sm_id)
        got: dict[str, set[str]] = {s: set() for s in sm["states"]}
        for t in sm["transitions"]:
            got[t["from"]].add(t["to"])
        return got, {s: set(v) for s, v in (count_engine.COUNT_TRANSITIONS if sm_id == "inventory-count" else count_engine.LINE_TRANSITIONS if sm_id == "count-line" else count_engine.PLAN_TRANSITIONS).items()}

    for sm_id in ("inventory-count", "count-line", "count-plan"):
        got, expected_map = _sm_map(sm_id)
        check(f"{sm_id} matches as-built engine transitions", got == expected_map, f"got={ {k: sorted(v) for k, v in got.items() if v} } expected={ {k: sorted(v) for k, v in expected_map.items() if v} }")

    # As-built coverage.
    core = core_tables()
    check("as-built core table count is 87", len(core) == 87, str(len(core)))
    cov = model["physical_table_coverage"]
    cov_tables = [row["table"] for row in cov]
    check("coverage count matches meta", len(cov) == model["meta"]["counts"]["physical_core_tables"])
    check("coverage has no duplicates", len(cov_tables) == len(set(cov_tables)))
    check("coverage equals as-built core tables", set(cov_tables) == set(core), f"missing={sorted(set(core) - set(cov_tables))[:3]} extra={sorted(set(cov_tables) - set(core))[:3]}")
    check("each core table maps exactly once", all(sum(1 for e in ents if t in e["source_tables"]) == 1 for t in core), "some table mapped != 1 time")
    all_source = [t for e in ents for t in e["source_tables"]]
    check("no duplicate source-table references", len(all_source) == len(set(all_source)), str([t for t in set(all_source) if all_source.count(t) > 1]))
    extra_non_core = sorted(set(all_source) - set(core) - {"platform.document_link", "platform.source_document_type"})
    check("only documented non-core table reference", not extra_non_core, str(extra_non_core))
    from app.core.models.platform import document_link as _platform_document_link  # noqa: E402
    from app.core.models.platform import source_document_type as _platform_source_document_type  # noqa: E402

    platform_columns = {c.name for c in _platform_document_link.columns}
    check(
        "DocumentLink resolves platform.document_link metadata",
        "platform.document_link" in all_source
        and "DocumentLink" in ids
        and {"link_type", "from_type", "from_id", "to_type", "to_id"} <= platform_columns,
        str(sorted(platform_columns)),
    )
    registry_columns = {c.name for c in _platform_source_document_type.columns}
    check(
        "SourceDocumentType resolves platform.source_document_type metadata",
        "platform.source_document_type" in all_source
        and "SourceDocumentType" in ids
        and {"code", "label", "domain", "is_active"} <= registry_columns
        and "tenant_id" not in registry_columns,
        str(sorted(registry_columns)),
    )

    # Runtime API surface families.
    paths = runtime_paths()
    api_checked = 0
    unresolved: list[str] = []
    if paths is not None:
        for ent in ents:
            for surface in ent["api_surface"]:
                rx = surface_regex(surface)
                if rx is None:
                    continue
                api_checked += 1
                if not any(rx.match(p) for p in paths):
                    unresolved.append(f"{ent['id']}: {surface}")
    check("runtime OpenAPI present", paths is not None)
    check("all entity API surfaces resolve (soft check)", not unresolved, "; ".join(unresolved[:8]))
    check("runtime has exactly 1023 paths (current)", paths is not None and len(paths) == 1023, str(len(paths) if paths else "n/a"))

    # ERD and build consistency.
    erd_path = ROOT / "inventory-erd.mmd"
    erd = erd_path.read_text(encoding="utf-8") if erd_path.exists() else ""
    expected = build_model.build_erd()
    check("ERD equals generated model ERD", erd == expected)
    check("ERD has erDiagram", erd.startswith("%%") and "erDiagram" in erd)
    erd_entities = set(re.findall(r"^  ([A-Za-z][A-Za-z0-9_]*) \{", erd, flags=re.M))
    check("ERD contains core entities", erd_entities >= {"Item", "Location", "Bin", "InventoryStatus", "InventoryTransaction", "InventoryTransactionLine", "InventoryTransactionDetail", "InventoryBalance", "InventoryCommitment", "InventoryCount", "ItemCost", "CostLayer", "CostLedgerEntry", "ConsignmentAgreement"}, f"found {len(erd_entities)}")
    erd_relation_count = len(re.findall(r"\|\|--|--\|\||\}o--", erd))
    expected_erd_relations = sum(
        1 for r in rels if r["from"] not in build_model.ERD_EXCLUDED and r["to"] not in build_model.ERD_EXCLUDED
    )
    check("ERD has exactly the expected relation count", erd_relation_count == expected_erd_relations, f"erd={erd_relation_count} expected={expected_erd_relations}")
    check("ERD entity boxes exclude supporting entities", erd_entities == (ids and {e["id"] for e in ents if e["id"] not in build_model.ERD_EXCLUDED}), f"found={len(erd_entities)}")
    svg_path = ROOT / "inventory-erd.svg"
    svg_ok = False
    svg_detail = "missing"
    if svg_path.exists():
        try:
            root = ET.parse(svg_path).getroot()
            svg_ok = root.tag.endswith("svg")
            svg_detail = root.tag
        except Exception as exc:  # noqa: BLE001
            svg_detail = f"{type(exc).__name__}: {exc}"
    check("ERD SVG preview well-formed", svg_ok, svg_detail)
    if svg_ok:
        svg_text = html.unescape(svg_path.read_text(encoding="utf-8"))
        missing_svg = [e for e in erd_entities if e not in svg_text]
        for r in rels:
            if r["from"] in build_model.ERD_EXCLUDED or r["to"] in build_model.ERD_EXCLUDED:
                continue
            label = r["meaning"] + ("" if r["enforcement"] == "fk" else f" [{r['enforcement']}]")
            if label not in svg_text:
                missing_svg.append(label)
        check("ERD SVG content matches ERD entities and relation labels", not missing_svg, str(missing_svg[:6]))

    # Deliverable files.
    expected_files = [
        "README.md", "INVENTORY-DATA-MODEL.md", "ENTITY-CATALOGUE.md", "API-REVIEW.md",
        "GAP-REMEDIATION-PLAN.md", "inventory-data-model.json", "inventory-erd.mmd", "inventory-erd.svg",
        "physical-coverage.md", "build_model.py", "validate_model.py",
        "research/api-review.md", "research/model-audit.md", "research/netsuite-reference.md",
    ]
    missing = [f for f in expected_files if not (ROOT / f).exists() or (ROOT / f).stat().st_size == 0]
    check("all deliverables exist and are non-empty", not missing, str(missing))

    # Model-to-README consistency (counts the user will quote).
    readme = (ROOT / "README.md").read_text(encoding="utf-8") if (ROOT / "README.md").exists() else ""
    for token in ("52 logical entities", "87 physical", "26 invariants", "69 named relationships", "16 state machines", "1,829"):
        check(f"README states {token!r}", token in readme)

    summary = {
        "baseline": "8058075",
        "entities": len(ents),
        "domains": len(model["domains"]),
        "relationships": len(rels),
        "invariants": len(invs),
        "state_machines": len(sms),
        "core_tables": len(core),
        "api_surfaces_checked": api_checked,
        "api_surfaces_unresolved": len(unresolved),
        "erd_entities": len(erd_entities),
        "checks": len(checks),
        "failed": len(errors),
    }
    return errors, {"checks": checks, "summary": summary, "unresolved": unresolved}


def report(errors: list[str], data: dict) -> str:
    s = data["summary"]
    lines = [
        "# Model validation report",
        "",
        "Generated by `python3 inventory-data-model/validate_model.py --write-report`.",
        "",
        f"- **Baseline:** `{s['baseline']}`",
        f"- **Result:** {'PASS' if not errors else 'FAIL'} — {s['checks'] - s['failed']} / {s['checks']} checks passed, {s['failed']} failed",
        f"- **Model:** {s['entities']} entities, {s['domains']} domains, {s['relationships']} relationships, {s['invariants']} invariants, {s['state_machines']} state machines",
        f"- **Coverage:** {s['core_tables']} / 87 physical core tables mapped exactly once",
        f"- **API surface:** {s['api_surfaces_checked']} surface families checked against `deployment/runtime.openapi.json`; {s['api_surfaces_unresolved']} unresolved",
        f"- **ERD:** {s['erd_entities']} entity boxes in `inventory-erd.mmd`",
        "",
        "**Scope:** structural validation only. The validator reads the generated artifacts, SQLAlchemy metadata and the "
        "committed runtime OpenAPI document; it does not query PostgreSQL, call HTTP endpoints, or prove runtime "
        "behaviour. Count state machines are compared directly to the as-built `app.modules.counts.engine` transition "
        "dicts; other state machines are checked for internal state resolution and some carry as-built/target "
        "notes in the JSON (e.g. transfer-order-*, cogs-adjustment). See the gap plan for the behavioural reconciliation and test gates.",
        "",
        "## Checks",
        "",
        "| Check | Result |",
        "|---|---|",
    ]
    for name, result in data["checks"].items():
        lines.append(f"| {name} | {result} |")
    if data["unresolved"]:
        lines += ["", "## Unresolved API surface patterns", ""]
        lines += [f"- `{x}`" for x in data["unresolved"]]
    if errors:
        lines += ["", "## Failures", ""]
        lines += [f"- {e}" for e in errors]
    lines += [
        "",
        "## How to reproduce",
        "",
        "```bash",
        "python3 inventory-data-model/build_model.py",
        "python3 inventory-data-model/validate_model.py",
        "```",
        "",
        "The validator is read-only: it loads the generated JSON/ERD, SQLAlchemy metadata and the committed runtime OpenAPI document. It does not query a database, write files (unless `--write-report` is used), or modify tracked files.",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    errors, data = run()
    print(report(errors, data), end="")
    if "--write-report" in sys.argv:
        (ROOT / "VALIDATION.md").write_text(report(errors, data), encoding="utf-8")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
