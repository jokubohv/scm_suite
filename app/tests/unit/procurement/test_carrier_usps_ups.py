"""Exercise the two distinct tracking protocols without contacting a carrier."""

import json
from datetime import UTC, date, datetime

import httpx
import pytest

from app.modules.procurement.carrier_http import CarrierHTTP, Scan, Snapshot, TrackingError
from app.modules.procurement.carrier_usps_ups import ups, usps

PROFILE = {"client_id": "fixture", "client_secret": "secret"}
USPS_NUMBER = "9400000000000000000001"
UPS_NUMBER = "1Z0000000000000001"


def token():
    return httpx.Response(200, json={"access_token": "test-token", "token_type": "Bearer", "expires_in": 3600})


async def test_usps_matches_the_barcode_and_retains_only_safe_aware_scans():
    def respond(request):
        assert request.method == "POST"
        if request.url.path == "/oauth2/v3/token":
            assert str(request.url) == "https://apis.usps.com/oauth2/v3/token"
            assert json.loads(request.content) == {**PROFILE, "grant_type": "client_credentials"}
            return token()
        assert str(request.url) == "https://apis.usps.com/tracking/v3r2/tracking"
        assert request.headers["Authorization"] == "Bearer test-token"
        assert json.loads(request.content) == [{"trackingNumber": USPS_NUMBER}]
        return httpx.Response(
            200,
            json=[
                {
                    "trackingNumber": USPS_NUMBER,
                    "status": "Delivered, Front Door/Porch",
                    "statusCategory": "Delivered",
                    "trackingEvents": [
                        {
                            "eventType": "Delivered, Front Door/Porch",
                            "recipientName": "Sensitive",
                            "GMTTimestamp": "2026-07-01T13:13:11Z",
                        },
                        {"eventType": "Out for Delivery", "eventTimestamp": "2026-07-01T07:00:00-04:00"},
                        {"eventType": "Accepted", "eventTimestamp": "2026-06-30"},
                    ],
                }
            ],
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await usps(CarrierHTTP(client), PROFILE, USPS_NUMBER)
    when = datetime(2026, 7, 1, 13, 13, 11, tzinfo=UTC)
    assert result == Snapshot(
        "DELIVERED",
        when,
        None,
        (
            Scan("DELIVERED", when),
            Scan("OUT_FOR_DELIVERY", datetime(2026, 7, 1, 11, tzinfo=UTC)),
        ),
    )


async def test_ups_required_headers_gmt_scan_and_reschedule():
    def respond(request):
        if request.method == "POST":
            assert str(request.url) == "https://onlinetools.ups.com/security/v1/oauth/token"
            assert request.headers["Authorization"].startswith("Basic ")
            assert request.content == b"grant_type=client_credentials"
            return token()
        assert request.method == "GET"
        assert request.url.host == "onlinetools.ups.com" and request.url.path == f"/api/track/v1/details/{UPS_NUMBER}"
        assert request.headers["Authorization"] == "Bearer test-token"
        assert request.headers["transId"] and request.headers["transactionSrc"]
        assert request.url.params.get("returnSignature", "false") == "false"
        box = {
            "trackingNumber": UPS_NUMBER,
            "currentStatus": {"type": "I", "code": "OT", "description": "Out for Delivery"},
            "deliveryDate": [{"type": "SDD", "date": "20260701"}, {"type": "RDD", "date": "20260702"}],
            "activity": [
                {"status": {"type": "I", "code": "OT"}, "gmtDate": "20260702", "gmtTime": "74700"},
                {"status": {"type": "I"}, "date": "20260701", "time": "235900", "gmtOffset": "-05:00"},
            ],
        }
        return httpx.Response(
            200, json={"trackResponse": {"shipment": [{"inquiryNumber": UPS_NUMBER, "package": [box]}]}}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await ups(CarrierHTTP(client), PROFILE, UPS_NUMBER)
    when = datetime(2026, 7, 2, 7, 47, tzinfo=UTC)
    assert result == Snapshot(
        "OUT_FOR_DELIVERY",
        when,
        date(2026, 7, 2),
        (
            Scan("OUT_FOR_DELIVERY", when),
            Scan("IN_TRANSIT", datetime(2026, 7, 2, 4, 59, tzinfo=UTC)),
        ),
    )


@pytest.mark.parametrize(
    ("lookup", "number", "body"),
    [
        (usps, USPS_NUMBER, [{"trackingNumber": USPS_NUMBER, "status": "Delivered"}] * 2),
        (
            ups,
            UPS_NUMBER,
            {
                "trackResponse": {
                    "shipment": [{"package": [{"trackingNumber": "OTHER", "currentStatus": {"type": "D"}}]}]
                }
            },
        ),
    ],
)
async def test_ambiguous_or_unrelated_package_cannot_confirm_delivery(lookup, number, body):
    def respond(request):
        return token() if request.url.path.endswith("/token") else httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(TrackingError):
            await lookup(CarrierHTTP(client), PROFILE, number)


async def test_new_usps_status_cannot_be_inferred_as_delivered_from_summary_or_stale_history():
    def respond(request):
        if request.url.path.endswith("/token"):
            return token()
        return httpx.Response(
            200,
            json=[
                {
                    "trackingNumber": USPS_NUMBER,
                    "status": "Delivery Status Not Updated",
                    "statusSummary": "Previously delivered",
                    "deliveryDateExpectation": {"expectedDeliveryDate": "2026-06-01"},
                    "trackingEvents": [
                        {"eventType": "Delivery Status Not Updated", "eventTimestamp": "2026-05-31T11:12:00"},
                        {"eventType": "Delivered", "GMTTimestamp": "2026-05-30T13:00:00Z"},
                    ],
                }
            ],
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await usps(CarrierHTTP(client), PROFILE, USPS_NUMBER)
    assert result.status == "EXCEPTION" and result.at is None
    assert result.eta == date(2026, 6, 1)


@pytest.mark.parametrize(
    ("lookup", "number", "body"),
    [
        (
            usps,
            USPS_NUMBER,
            [
                {
                    "trackingNumber": USPS_NUMBER,
                    "status": "Delivered to Agent for Final Delivery",
                    "trackingEvents": [{"eventType": "Accepted", "GMTTimestamp": "2026-05-30T13:00:00Z"}],
                }
            ],
        ),
        (
            ups,
            UPS_NUMBER,
            {
                "trackResponse": {
                    "shipment": [
                        {
                            "package": [
                                {
                                    "trackingNumber": UPS_NUMBER,
                                    "currentStatus": {"type": "X"},
                                    "activity": [{"status": {"type": "I"}, "gmtDate": "20260530", "gmtTime": "130000"}],
                                }
                            ]
                        }
                    ]
                }
            },
        ),
    ],
)
async def test_no_final_delivery_from_intermediary_or_timestamp_from_unrelated_scan(lookup, number, body):
    def respond(request):
        return token() if request.url.path.endswith("/token") else httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await lookup(CarrierHTTP(client), PROFILE, number)
    assert result.status != "DELIVERED"
    assert result.at is None
    assert result.events[0].status == "IN_TRANSIT"
