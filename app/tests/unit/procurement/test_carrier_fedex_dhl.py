"""Exercise real tracking request construction and response normalization with simulated carriers."""

import json
from datetime import date, datetime
from urllib.parse import parse_qs

import httpx
import pytest

from app.modules.procurement.carrier_fedex_dhl import dhl, fedex
from app.modules.procurement.carrier_http import CarrierHTTP, Scan, Snapshot, TrackingError

NUMBER = "123456789012"
PROFILE = {"client_id": "test-client", "client_secret": "test-secret", "api_key": "test-key"}
WHEN = "2026-10-06T14:15:16-04:00"


def _fedex_body(*results):
    return {"output": {"completeTrackResults": [{"trackingNumber": NUMBER, "trackResults": list(results)}]}}


async def test_fedex_oauth_and_tracking_preserve_eta_and_only_matched_event_time():
    def respond(request):
        assert request.method == "POST"
        if str(request.url) == "https://apis.fedex.com/oauth/token":
            assert parse_qs(request.content.decode()) == {
                "grant_type": ["client_credentials"],
                "client_id": ["test-client"],
                "client_secret": ["test-secret"],
            }
            return httpx.Response(200, json={"access_token": "simulated-bearer"})
        assert str(request.url) == "https://apis.fedex.com/track/v1/trackingnumbers"
        assert request.headers["authorization"] == "Bearer simulated-bearer"
        assert json.loads(request.content) == {
            "trackingInfo": [{"trackingNumberInfo": {"trackingNumber": NUMBER}}],
            "includeDetailedScans": True,
        }
        return httpx.Response(
            200,
            json=_fedex_body(
                {
                    "trackingNumberInfo": {"trackingNumber": NUMBER},
                    "latestStatusDetail": {"derivedCode": "OD", "description": "private name"},
                    "scanEvents": [
                        {"eventType": "OD", "date": WHEN, "scanLocation": {"city": "private city"}},
                        {"eventType": "IT", "date": "2026-10-06T19:00:00Z"},
                    ],
                    "dateAndTimes": [
                        {"type": "SHIP", "dateTime": "2026-10-05T17:00:00-04:00"},
                        {"type": "ESTIMATED_DELIVERY", "dateTime": "2026-10-06T23:59:00-04:00"},
                    ],
                }
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await fedex(CarrierHTTP(client), PROFILE, NUMBER)
    assert result.status == "OUT_FOR_DELIVERY"
    assert result.at == datetime.fromisoformat(WHEN)
    assert result.eta == date(2026, 10, 6)
    assert Scan("OUT_FOR_DELIVERY", result.at) in result.events
    assert "private" not in repr(result)


async def test_dhl_return_delivery_does_not_mean_customer_delivery_or_guess_timezone():
    def respond(request):
        assert request.method == "GET"
        assert str(request.url) == "https://api-eu.dhl.com/track/shipments?trackingNumber=" + NUMBER
        assert request.headers["DHL-API-Key"] == PROFILE["api_key"]
        assert "authorization" not in request.headers
        return httpx.Response(
            200,
            json={
                "shipments": [
                    {
                        "id": NUMBER,
                        "returnFlag": True,
                        "details": {"receiver": {"name": "private name"}},
                        "status": {"statusCode": "delivered", "timestamp": "2026-10-06T12:01:00"},
                        "events": [{"statusCode": "delivered", "timestamp": WHEN}],
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await dhl(CarrierHTTP(client), PROFILE, NUMBER)
    assert result == Snapshot("RETURNED", None, None, (Scan("RETURNED", datetime.fromisoformat(WHEN)),))


@pytest.mark.parametrize(
    ("provider", "body", "error"),
    [
        (
            fedex,
            _fedex_body(
                {"trackingNumberInfo": {"trackingNumber": "OTHER"}, "latestStatusDetail": {"derivedCode": "DL"}}
            ),
            "AMBIGUOUS",
        ),
        (
            fedex,
            _fedex_body(
                {"trackingNumberInfo": {"trackingNumber": NUMBER}}, {"trackingNumberInfo": {"trackingNumber": "CHILD"}}
            ),
            "AMBIGUOUS",
        ),
        (
            fedex,
            _fedex_body({"error": {"code": "TRACKING.TRACKINGNUMBER.NOTFOUND", "message": "private"}}),
            "NOT_FOUND",
        ),
        (dhl, {"shipments": [{"id": "OTHER", "status": {"statusCode": "delivered"}}]}, "AMBIGUOUS"),
        (dhl, {"shipments": [{"id": NUMBER}, {"id": NUMBER}]}, "AMBIGUOUS"),
        (
            dhl,
            {"shipments": [{"id": NUMBER, "status": {"statusCode": "delivered"}, "returnFlag": "false"}]},
            "INVALID_RESPONSE",
        ),
    ],
)
async def test_ambiguous_packages_and_provider_errors_cannot_report_delivery(provider, body, error):
    def respond(request):
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json={"access_token": "simulated-bearer"})
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(TrackingError) as exc:
            await provider(CarrierHTTP(client), PROFILE, NUMBER)
    assert exc.value.code == error
    assert "private" not in str(exc.value)


async def test_dhl_snapshot_uses_current_status_even_with_a_late_pre_transit_event():
    def respond(request):
        return httpx.Response(
            200,
            json={
                "shipments": [
                    {
                        "id": NUMBER,
                        "status": {"statusCode": "transit", "timestamp": WHEN},
                        "estimatedTimeOfDelivery": "2026-10-07T22:00:00+02:00",
                        "events": [{"timestamp": "2026-10-06T20:30:00Z", "statusCode": "pre-transit"}],
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await dhl(CarrierHTTP(client), PROFILE, NUMBER)
    assert result.status == "IN_TRANSIT"
    assert result.at == datetime.fromisoformat(WHEN)
    assert result.eta == date(2026, 10, 7)
