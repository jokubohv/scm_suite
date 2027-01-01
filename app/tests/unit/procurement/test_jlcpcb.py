"""JLCPCB protocol fixtures at the HTTP transport boundary. No partner account required."""

import base64
import hashlib
import hmac
import json
import re

import httpx
import pytest

from app.modules.procurement.jlcpcb import JLCPCB, SupplierError, _authorization

PROFILE = {
    "account_ref": "buyer-1",
    "app_id": "fixture-app",
    "access_key": "fixture-access",
    "secret_key": "fixture-key",
}
ADDRESS = {
    "firstName": "Test",
    "lastName": "Buyer",
    "country": "CN",
    "city": "Test City",
    "streetAddress": "Fixture street",
    "cellOrMobileNumber": "00000000",
}
ORDERING = {
    "currency": "USD",
    "multiple": 5,
    "ordering_enabled": True,
    "stock_fee_policy_verified": True,
    "shipping_address": ADDRESS,
}
DETAIL = "/overseas/openapi/component/getComponentDetailByCode"


def adapter(monkeypatch, handler, **settings):
    config = {"tenant-1": {"handle": {**PROFILE, **settings}}}
    monkeypatch.setenv("SCM_JLCPCB_CREDENTIALS", json.dumps(config))
    return JLCPCB("buyer-1", "handle", "tenant-1", transport=httpx.MockTransport(handler))


def success(data):
    return httpx.Response(200, json={"success": True, "code": 200, "data": data})


def test_authorization_matches_cli_vector():
    # Generated offline with @jlcpcb-api/openapi-cli 0.5.1 dist/sign.js using only fixture credentials.
    assert _authorization(
        PROFILE, DETAIL, b'{"componentCodes":["C8734"]}', 1700000000, "0123456789ABCDEFGHijklmnopqrstuv"
    ) == (
        'JOP appid="fixture-app",accesskey="fixture-access",timestamp="1700000000",'
        'nonce="0123456789ABCDEFGHijklmnopqrstuv",signature="ORZ3JMoZmkr0aWR8lzsA7SdxboYYhSdEL7veBplCil4="'
    )


async def test_part_signs_exact_bytes_and_keeps_public_presale_and_unknown_distinct(monkeypatch):
    def provider(request):
        assert request.method == "POST" and str(request.url) == "https://open.jlcpcb.com" + DETAIL
        assert request.headers["Content-Type"] == request.headers["Accept"] == "application/json"
        assert request.content == b'{"componentCodes":["C8734","C82899"]}'
        auth = dict(re.findall(r'([a-z]+)="([^"]*)"', request.headers["Authorization"]))
        assert re.fullmatch("[A-Za-z0-9]{32}", auth["nonce"])
        signed = f"POST\n{DETAIL}\n{auth['timestamp']}\n{auth['nonce']}\n".encode() + request.content + b"\n"
        assert auth["signature"] == base64.b64encode(hmac.digest(b"fixture-key", signed, hashlib.sha256)).decode()
        assert all(0 < value <= 15 for value in request.extensions["timeout"].values())
        return httpx.Response(
            200,
            content=b"""{"code":200,"success":true,"data":[
          {"componentCode":"C8734","componentModel":"STM32","description":"MCU","componentSpecification":"LQFP-48",
           "stockCount":100,"canPresaleNumber":0,"leastNumber":0,"encapsulationNumber":3000,
           "priceRanges":[{"startQuantity":1,"endQuantity":-1,"unitPrice":0.000123456789123456789}]},
          {"componentCode":"C82899","canPresaleNumber":null,"stockCount":null}
        ]}""",
        )

    part, other = await adapter(monkeypatch, provider).parts(["C8734", "C82899"])
    assert (part["name"], part["model"], part["package"]) == ("MCU", "STM32", "LQFP-48")
    assert (part["stock"], part["presale"], part["minimum_qty"]) == ("100", "0", "1")
    assert part["currency"] is None and part["multiple"] is None
    assert part["prices"] == [{"minimum": "1", "maximum": None, "unit_price": "0.000123456789123456789"}]
    assert other["stock"] is None and other["presale"] is None


async def test_private_balance_paging_and_missing_sources(monkeypatch):
    def provider(request):
        assert request.url.path.endswith("/component/getPrivateComponentLibrary")
        assert json.loads(request.content) == {"currentPage": 2, "pageSize": 2}
        return success(
            [
                {
                    "componentCode": "C8734",
                    "jlcpcbParts": 5,
                    "consignedParts": 2,
                    "globalSourcingParts": 1,
                    "idleStock": 0,
                },
                {"componentCode": "C82899", "jlcpcbParts": 0},
            ]
        )

    page = await adapter(monkeypatch, provider).balances(2, 2)
    whole, partial = page["items"]
    assert page["next_page"] == 3 and whole["quantity"] == "8"
    assert whole["consigned_parts"] == "2" and whole["usable"] is None and whole["reserved"] is None
    assert partial["jlcpcb_parts"] == "0" and partial["quantity"] is None


@pytest.mark.parametrize(
    ("status", "payload", "code"),
    [
        (401, None, "SUPPLIER_UNAUTHORIZED"),
        (200, {"success": False, "code": 403, "message": "private supplier reply"}, "SUPPLIER_FORBIDDEN"),
        (200, {"success": False, "code": 429}, "SUPPLIER_RATE_LIMITED"),
        (200, {"success": True, "code": 200, "data": []}, "SUPPLIER_UNCONFIRMED"),
        (200, {"success": True, "code": 200, "data": [{"componentCode": "C123"}]}, "SUPPLIER_INVALID_RESPONSE"),
        (
            200,
            {"success": True, "code": 200, "data": [{"componentCode": "C8734", "stockCount": False}]},
            "SUPPLIER_INVALID_RESPONSE",
        ),
        (200, {"success": False, "code": 200, "message": "private supplier reply"}, "SUPPLIER_INVALID_RESPONSE"),
        (302, None, "SUPPLIER_INVALID_RESPONSE"),
    ],
)
async def test_provider_errors_are_sanitized_and_redirects_never_followed(monkeypatch, status, payload, code):
    def provider(request):
        assert request.url.host == "open.jlcpcb.com"
        return httpx.Response(status, json=payload, headers={"Location": "https://other.invalid/"})

    with pytest.raises(SupplierError) as exc:
        await adapter(monkeypatch, provider).parts(["C8734"])
    assert exc.value.code == code
    assert "private supplier reply" not in str(exc.value)


def test_reference_cannot_cross_tenants_or_accounts(monkeypatch):
    adapter(monkeypatch, lambda _: pytest.fail("unexpected call"))
    for tenant, account in [("tenant-2", "buyer-1"), ("tenant-1", "buyer-2")]:
        with pytest.raises(SupplierError) as exc:
            JLCPCB(account, "handle", tenant)
        assert exc.value.code == "CREDENTIAL_UNAVAILABLE"
        assert "fixture-key" not in str(exc.value)


async def test_stock_order_protocol_preserves_pending_state_without_payment_or_address_disclosure(monkeypatch):
    def provider(request):
        if request.url.path.endswith("/smtComponent/order/create"):
            assert json.loads(request.content) == {
                "shippingAddress": ADDRESS,
                "items": [{"presaleType": "stock", "componentCode": "C8734", "presaleNumber": 10}],
            }
            return success({"batchNum": "PB001", "status": "CREATING"})
        assert request.url.path.endswith("/smtComponent/order/detail")
        assert json.loads(request.content) == {"batchNum": "PB001"}
        return success(
            {
                "batchNum": "PB001",
                "batchStatus": "AWAITING_PAYMENT",
                "customerCode": "private",
                "orders": [
                    {
                        "presaleOrderNo": "PR001",
                        "orderStatus": "CREATED",
                        "goods": [
                            {"componentCode": "C8734", "presaleNumber": 10, "goodsStatus": 10, "unitPrice": 2.35}
                        ],
                    }
                ],
            }
        )

    client = adapter(monkeypatch, provider, **ORDERING)
    payload = client.prepare_order([{"code": "C8734", "quantity": "10.000"}])
    assert await client.submit(payload) == {"batch_number": "PB001", "status": "CREATING"}
    detail = await client.order("PB001")
    assert detail["status"] == "AWAITING_PAYMENT" and detail["lines"][0]["quantity"] == "10"
    assert detail["lines"][0]["status"] == "CONFIRMED" and "private" not in str(detail)


async def test_incomplete_profile_invalid_quantities_and_changed_wire_data_fail_before_dispatch(monkeypatch):
    def forbidden(_):
        pytest.fail("unexpected dispatch")

    lines = [{"code": "C8734", "quantity": 10}]
    with pytest.raises(SupplierError, match="SUPPLIER_ORDERING_DISABLED"):
        adapter(monkeypatch, forbidden, **{**ORDERING, "stock_fee_policy_verified": False}).prepare_order(lines)
    client = adapter(monkeypatch, forbidden, **ORDERING)
    for quantity in ("2.5", True, 7):
        with pytest.raises(SupplierError, match="SUPPLIER_INVALID_REQUEST"):
            client.prepare_order([{"code": "C8734", "quantity": quantity}])
    with pytest.raises(SupplierError, match="SUPPLIER_INVALID_REQUEST"):
        await client.submit({**client.prepare_order(lines), "autoPayType": "BALANCE"})


async def test_order_timeout_never_replays_the_purchase(monkeypatch):
    attempts = 0

    def timeout(request):
        nonlocal attempts
        attempts += 1
        raise httpx.ReadTimeout("fixture-key", request=request)

    client = adapter(monkeypatch, timeout, **ORDERING)
    with pytest.raises(SupplierError) as exc:
        await client.submit(client.prepare_order([{"code": "C8734", "quantity": "5"}]))
    assert attempts == 1 and exc.value.code == "SUPPLIER_TIMEOUT"
    assert "fixture-key" not in str(exc.value)


async def test_transient_read_retries_once_and_rejects_overlapping_price_tiers(monkeypatch):
    attempts = 0

    def provider(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(503)
        return success(
            [
                {
                    "componentCode": "C8734",
                    "priceRanges": [
                        {"startQuantity": 1, "endQuantity": 10, "unitPrice": "2.50"},
                        {"startQuantity": 10, "endQuantity": -1, "unitPrice": "2.35"},
                    ],
                }
            ]
        )

    with pytest.raises(SupplierError, match="SUPPLIER_INVALID_RESPONSE"):
        await adapter(monkeypatch, provider).parts(["C8734"])
    assert attempts == 2


async def test_dispatch_rechecks_revocation(monkeypatch):
    client = adapter(monkeypatch, lambda _: pytest.fail("unexpected purchase"), **ORDERING)
    payload = client.prepare_order([{"code": "C8734", "quantity": 5}])
    monkeypatch.delenv("SCM_JLCPCB_CREDENTIALS")
    with pytest.raises(SupplierError, match="CREDENTIAL_UNAVAILABLE"):
        await client.submit(payload)
