#!/usr/bin/env python3
"""Derive the FS-01 ``item.master@1.0.0`` implementation-backed fragment from the mounted router.

Replaces the 59 FS-01 skeleton operations (placeholder 200 bodies, no request bodies, no
``security``) with operations from ``app.api.routers.item_master.router``:

* real request/response schemas from ``app.openapi()`` (``$ref``s inlined);
* all 59 spec operations plus the three mounted item-master operations the spec did not list
  (``GET/PUT /items/{item_id}/custom-fields`` and ``POST /items/{item_id}/convert-to-inventory``);
* ``security`` copied from the runtime operation (BearerAuth | ApiKeyAuth);
* ``x-required-scopes`` derived from each route's ``require_scope`` dependency (the router has no
  ``ROUTE_SCOPES`` table);
* ``Idempotency-Key`` parameters copied verbatim from the runtime operation. The runtime now declares
  the 26 item-master write headers required (matching the handler); the builder copies that verbatim; that
  is a runtime source defect and is intentionally **not** papered over here. The 24 pre-existing
  FS-01 spec ``x-idempotency`` hints are carried over unchanged (they do not alter the header).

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

IDEMPOTENCY_ABSENT = {"", "—", "-", "n/a", "none"}


def _spec_idempotency_hints() -> dict[tuple[str, str], str]:
    """Carry the FS-01 spec's pre-existing ``x-idempotency`` hints onto the runtime-backed ops.

    The hints do not change the runtime header parameters: those are copied verbatim (and the
    runtime and contract declare them required where the handler enforces the header).
    """
    from app.contracts.parse_specs import build_model

    model = build_model()
    return {
        (endpoint.method.upper(), endpoint.path): endpoint.idempotency
        for feature_set in model.feature_sets
        if feature_set.id == "FS-01"
        for endpoint in feature_set.endpoints
        if endpoint.idempotency.strip().lower() not in IDEMPOTENCY_ABSENT
    }


def build_fragment() -> dict[str, Any]:
    from app.api.routers.item_master.router import router

    return build_router_fragment(
        router,
        feature_set="FS-01",
        contracts=["item.master"],
        operation_prefix="fs01",
        title="FS-01 item.master — implementation-backed contract fragment",
        description=(
            "Derived from app.openapi() for the mounted FS-01 item-master router; "
            "implementation-backed operations merged over the spec skeleton."
        ),
        generated_by="app/contracts/item_master/build_from_app.py",
        idempotency_hints=_spec_idempotency_hints(),
    )


def main(argv: list[str] | None = None) -> int:
    return run_builder(HERE, build_fragment, argv)


if __name__ == "__main__":
    raise SystemExit(main())
