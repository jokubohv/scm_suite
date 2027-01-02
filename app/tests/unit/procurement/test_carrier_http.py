"""Boundary failures which a successful shipment journey cannot exercise."""

import httpx
import pytest

from app.modules.procurement.carrier_http import CarrierHTTP, TrackingError


async def test_no_redirect_or_secret_leak_and_preserve_retry_after():
    calls = []

    async def reply(request):
        calls.append(request.url.host)
        if request.url.path == "/redirect":
            return httpx.Response(307, headers={"Location": "https://example.com/secret"})
        return httpx.Response(429, headers={"Retry-After": "7200"}, text="secret")

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply), follow_redirects=True) as client:
        http = CarrierHTTP(client)
        for url in ("https://example.com", "https://apis.fedex.com/redirect"):
            with pytest.raises(TrackingError):
                await http.json("GET", url)
        with pytest.raises(TrackingError) as error:
            await http.json("GET", "https://apis.fedex.com/quota")
        assert error.value.code == "RATE_LIMITED"
        assert error.value.retry_after == 7200
        assert "secret" not in str(error.value)
        assert calls == ["apis.fedex.com", "apis.fedex.com"]


async def test_invalid_or_oversize_provider_message_is_never_used():
    async def reply(request):
        return httpx.Response(
            200,
            content=b'{"status": "OK", "status": "FAILED"}'
            if request.url.path == "/double"
            else b'["' + b"a" * 2_000_000 + b'"]',
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        for path in ("double", "large"):
            with pytest.raises(TrackingError, match="INVALID_RESPONSE"):
                await CarrierHTTP(client).json("GET", "https://apis.usps.com/" + path)
