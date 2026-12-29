#!/usr/bin/env python3
"""Derive the FS-04 ``inventory.balances@1.0.0`` implementation-backed fragment from the ledger router.

Only the five mounted balance read operations are owned by this contract (the rest of the
inventory-ledger router is owned by ``app/contracts/inventory_ledger``):

* ``GET /api/v1/inventory/availability``
* ``GET /api/v1/inventory/balances``
* ``GET /api/v1/inventory/balances/by-bin``
* ``GET /api/v1/inventory/balances/by-lot``
* ``GET /api/v1/inventory/in-transit``

The FS-04 spec skeleton for these five reads was stitched with the ledger path list; the builder
replaces exactly those operations with the mounted runtime ones (the ledger builder excludes the
same three prefixes, so the two builders never overwrite each other). ``x-required-scopes`` is
derived from the route dependency graph (``inventory.balance.read``); ``security`` is copied from
runtime (BearerAuth | ApiKeyAuth); response schemas come from ``app.openapi()`` with ``$ref``s
inlined.

Deterministic output; ``--check`` fails when the committed fragment is stale.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.contracts.mounted_builders import build_router_fragment, run_builder  # noqa: E402

BALANCE_READ_PATHS = frozenset(
    {
        "/api/v1/inventory/availability",
        "/api/v1/inventory/balances",
        "/api/v1/inventory/balances/by-bin",
        "/api/v1/inventory/balances/by-lot",
        "/api/v1/inventory/in-transit",
    }
)


def build_fragment() -> dict[str, Any]:
    from app.api.routers.inventory_ledger.router import router as ledger_router

    fragment = build_router_fragment(
        ledger_router,
        feature_set="FS-04",
        contracts=["inventory.balances"],
        operation_prefix="fs04",
        title="FS-04 inventory.balances — implementation-backed contract fragment",
        description=(
            "Derived from app.openapi() for the five mounted FS-04 inventory balance read routes; "
            "implementation-backed operations merged over the spec skeleton."
        ),
        generated_by="app/contracts/inventory_balances/build_from_app.py",
        include_path=lambda path: path in BALANCE_READ_PATHS,
    )
    covered = set(fragment["paths"])
    if covered != BALANCE_READ_PATHS:
        raise SystemExit(f"inventory balance read coverage drifted: missing={sorted(BALANCE_READ_PATHS - covered)}")
    return fragment


def main(argv: list[str] | None = None) -> int:
    return run_builder(HERE, build_fragment, argv)


if __name__ == "__main__":
    raise SystemExit(main())
