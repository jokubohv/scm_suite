"""BUG-028 regression: pricing resolve currency validation + base-currency fallback semantics."""

from __future__ import annotations

from datetime import date
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.tests.integration.pricing.conftest import ITEM_A, ITEM_B, TENANT_ID, create_level, create_price

pytestmark = pytest.mark.integration


async def _resolve_raw(client: Any, *, currency: str, item_id: str | None = None, qty: str = "2") -> Any:
    return await client.post(
        "/api/v1/prices/resolve",
        json={
            "lines": [{"line_ref": "1", "item_id": item_id or str(ITEM_A), "quantity": qty, "uom": "EA"}],
            "currency_code": currency,
            "document_date": "2026-10-21",
        },
    )


async def test_unknown_currency_is_422_and_missing_currency_price_is_409(
    client: Any, seeded: dict[str, Any]
) -> None:
    level = await create_level(client, code="DEFAULT", currency="USD", is_default=True)
    await create_price(client, item_id=str(ITEM_A), level_id=level["id"], unit_price="10")

    unknown = await _resolve_raw(client, currency="ZZZ")
    assert unknown.status_code == 422, unknown.text
    assert unknown.json()["code"] == "UNKNOWN_CURRENCY"

    # EUR exists but has no EUR price row and pricing.allow_base_currency_fallback is false -> 409.
    missing = await _resolve_raw(client, currency="EUR")
    assert missing.status_code == 409, missing.text
    assert missing.json()["code"] == "PRICE_CURRENCY_MISSING"

    # Base-currency (USD) with a real price resolves normally.
    usd = await _resolve_raw(client, currency="USD")
    assert usd.status_code == 200, usd.text
    line = usd.json()["lines"][0]
    assert line["currency_code"] == "USD"
    assert line["unit_price"] == "10.000000000000"
    assert line["price_source"] == "LEVEL"


async def test_base_currency_no_price_remains_zero_none_per_step_3e(client: Any, seeded: dict[str, Any]) -> None:
    level = await create_level(client, code="DEFAULT", currency="USD", is_default=True)
    await create_price(client, item_id=str(ITEM_A), level_id=level["id"], unit_price="10")
    no_price = await _resolve_raw(client, currency="USD", item_id=str(ITEM_B))
    assert no_price.status_code == 200, no_price.text
    line = no_price.json()["lines"][0]
    assert line["unit_price"] == "0.000000000000"
    assert line["price_source"] == "NONE"


async def test_base_currency_fallback_uses_fx_when_enabled(client: Any, db_session: Any, seeded: dict[str, Any]) -> None:
    level = await create_level(client, code="DEFAULT", currency="USD", is_default=True)
    await create_price(client, item_id=str(ITEM_A), level_id=level["id"], unit_price="10")
    # Tenant setting pricing.allow_base_currency_fallback=true + an FX rate USD->EUR.
    await db_session.execute(
        text(
            "INSERT INTO platform.tenant_setting (id, tenant_id, namespace, key, value, value_type, is_default, version) "
            "VALUES (:id, :t, 'pricing', 'allow_base_currency_fallback', 'true'::jsonb, 'BOOL', false, 1) "
            "ON CONFLICT (tenant_id, namespace, key) DO UPDATE SET value = 'true'::jsonb"
        ),
        {"id": uuid4(), "t": TENANT_ID},
    )
    await db_session.execute(
        text(
            "INSERT INTO platform.exchange_rate (id, tenant_id, base_currency, quote_currency, rate_date, rate) "
            "VALUES (:id, :t, 'USD', 'EUR', :d, 0.5)"
        ),
        {"id": uuid4(), "t": TENANT_ID, "d": date(2026, 10, 1)},
    )
    await db_session.flush()

    resolved = await _resolve_raw(client, currency="EUR")
    assert resolved.status_code == 200, resolved.text
    line = resolved.json()["lines"][0]
    assert line["currency_code"] == "EUR"
    assert line["fallback_used"] is True
    assert line["unit_price"] == "5.000000000000"
    assert line["price_source"] == "LEVEL"

    # Even with fallback enabled, an unknown currency stays a 422 UNKNOWN_CURRENCY.
    unknown = await _resolve_raw(client, currency="ZZZ")
    assert unknown.status_code == 422
    assert unknown.json()["code"] == "UNKNOWN_CURRENCY"


async def test_legacy_string_false_fallback_setting_keeps_fallback_disabled(
    client: Any, db_session: Any, seeded: dict[str, Any]
) -> None:
    """F4: a legacy/string-encoded BOOL `"false"` must be false (not truthy) for fallback."""
    level = await create_level(client, code="DEFAULT", currency="USD", is_default=True)
    await create_price(client, item_id=str(ITEM_A), level_id=level["id"], unit_price="10")
    await db_session.execute(
        text(
            "INSERT INTO platform.tenant_setting (id, tenant_id, namespace, key, value, value_type, is_default, version) "
            "VALUES (:id, :t, 'pricing', 'allow_base_currency_fallback', '\"false\"'::jsonb, 'BOOL', false, 1) "
            "ON CONFLICT (tenant_id, namespace, key) DO UPDATE SET value = '\"false\"'::jsonb"
        ),
        {"id": uuid4(), "t": TENANT_ID},
    )
    await db_session.execute(
        text(
            "INSERT INTO platform.exchange_rate (id, tenant_id, base_currency, quote_currency, rate_date, rate) "
            "VALUES (:id, :t, 'USD', 'EUR', :d, 0.5)"
        ),
        {"id": uuid4(), "t": TENANT_ID, "d": date(2026, 10, 1)},
    )
    await db_session.flush()
    resolved = await _resolve_raw(client, currency="EUR")
    assert resolved.status_code == 409, resolved.text
    assert resolved.json()["code"] == "PRICE_CURRENCY_MISSING"


async def test_pricing_audit_event_persists_request_and_trace_correlation(
    client: Any, seeded: dict[str, Any], db_session: Any
) -> None:
    """BUG-035 / m1: pricing audit writer persists request_id + trace_id from the request context."""
    from app.core.context import RequestContext, reset_request_context, set_request_context

    request_id = f"req-pricing-{uuid4().hex[:10]}"
    trace_id = uuid4().hex
    token = set_request_context(RequestContext(correlation_id=request_id, trace_id=trace_id))
    try:
        level = await create_level(client, code=f"CORR-{uuid4().hex[:5]}", currency="USD", is_default=False)
    finally:
        reset_request_context(token)
    assert level["code"].startswith("CORR-")
    rows = (
        await db_session.execute(
            text(
                "SELECT action, request_id, trace_id FROM platform.audit_event "
                "WHERE tenant_id = :t AND action = 'pricing.price_level.created' AND resource_id = :rid"
            ),
            {"t": TENANT_ID, "rid": level["id"]},
        )
    ).mappings().all()
    assert len(rows) == 1
    assert rows[0]["request_id"] == request_id
    assert rows[0]["trace_id"] == trace_id
