"""R-11: read-only FS-09 POST commands are exempt from Idempotency-Key."""

from __future__ import annotations

from typing import Any

import pytest

pytestmark = pytest.mark.integration


async def test_explode_and_atb_calculate_need_no_idempotency_key(client: Any, world: dict[str, Any]) -> None:
    headers = {**world["headers"], "X-Test-Omit-Idempotency-Key": "1"}
    exploded = await client.post(
        f"/api/v1/assemblies/{world['assembly_item_id']}/explode", json={"qty": "1"}, headers=headers
    )
    assert exploded.status_code == 200, exploded.text
    atb = await client.post(
        "/api/v1/available-to-build/calculate",
        json={"item_id": str(world["assembly_item_id"]), "location_id": str(world["location_id"])},
        headers=headers,
    )
    assert atb.status_code == 200, atb.text
    assert "results" in atb.json()
