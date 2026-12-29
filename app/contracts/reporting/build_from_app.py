#!/usr/bin/env python3
"""Derive the FS-15 ``reporting.readmodels@1.0.0`` implementation-backed fragment from the router.

Replaces all 24 FS-15 skeleton operations (catalogue, 20 report views, two search endpoints and
`GET /reports/{report}/export`) with the mounted reporting router:

* real response/request schemas from ``app.openapi()`` (``$ref``s inlined); the report catalogue
  response carries the ``slug`` field, and the export operation keeps its runtime ``Response``
  shape (no JSON success schema, it can return CSV);
* ``x-required-scopes`` taken from the router's ``ROUTE_SCOPES`` (single catalogued scope per
  operation; ``/reports/stock-ledger`` is ``reporting.cost.view`` after the Phase 1 scope fix);
* ``security`` copied from the runtime operation (BearerAuth | ApiKeyAuth).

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


def build_fragment() -> dict[str, Any]:
    from app.api.routers.reporting.router import ROUTE_SCOPES, router

    return build_router_fragment(
        router,
        feature_set="FS-15",
        contracts=["reporting.readmodels"],
        operation_prefix="fs15",
        title="FS-15 reporting.readmodels — implementation-backed contract fragment",
        description=(
            "Derived from app.openapi() for the mounted FS-15 reporting router; "
            "implementation-backed operations merged over the spec skeleton."
        ),
        generated_by="app/contracts/reporting/build_from_app.py",
        declared_scopes=ROUTE_SCOPES,
    )


def main(argv: list[str] | None = None) -> int:
    return run_builder(HERE, build_fragment, argv)


if __name__ == "__main__":
    raise SystemExit(main())
