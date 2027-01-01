"""JLCPCB component API. Wire contract from @jlcpcb-api/openapi-cli 0.5.1."""

import asyncio
import base64
import hmac
import json
import os
import re
import secrets
import string
import time
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from app.core.security.errors import SecurityError

_ORIGIN = "https://open.jlcpcb.com"
_API = "/overseas/openapi"
_CREATE = _API + "/smtComponent/order/create"
_BAD_RESPONSE = "SUPPLIER_INVALID_RESPONSE"
_BAD_REQUEST = "SUPPLIER_INVALID_REQUEST"
_DISABLED = "SUPPLIER_ORDERING_DISABLED"
_NO_CREDENTIAL = "CREDENTIAL_UNAVAILABLE"
_MAX_INT = 2**31 - 1
_CODE = re.compile(r"C[0-9]{1,63}")
_REFERENCE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_ADDRESS_REQUIRED = {"firstName", "lastName", "country", "city", "streetAddress", "cellOrMobileNumber"}
_ADDRESS_LIMITS = {
    "firstName": 64,
    "lastName": 64,
    "country": 32,
    "city": 64,
    "streetAddress": 255,
    "cellOrMobileNumber": 32,
    "companyName": 128,
    "addressLine2": 255,
    "province": 64,
    "postalCode": 32,
}
_BATCH = ("AWAITING_PAYMENT", "PENDING", "REVIEWING", "PROCESSING", "AWAITING_STOCK", "COMPLETED", "CANCELLED")
_ORDER = ("CREATED", "PAID", "FINISHED", "CANCELED", "DELETED")
_GOODS = {10: "CONFIRMED", 20: "COMPLETED", 30: "CANCELED"}


class SupplierError(SecurityError):
    """Only stable local codes cross the adapter boundary."""

    http_status = 502

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _authorization(profile: dict[str, Any], path: str, body: bytes, timestamp: int, nonce: str) -> str:
    signed = f"POST\n{path}\n{timestamp}\n{nonce}\n".encode() + body + b"\n"
    signature = base64.b64encode(hmac.digest(profile["secret_key"].encode(), signed, "sha256")).decode()
    return (
        f'JOP appid="{profile["app_id"]}",accesskey="{profile["access_key"]}",'
        f'timestamp="{timestamp}",nonce="{nonce}",signature="{signature}"'
    )


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _profile(tenant: str, reference: str, account: str) -> dict[str, Any]:
    try:
        configs = json.loads(os.environ["SCM_JLCPCB_CREDENTIALS"], object_pairs_hook=_unique_keys)
        profile = configs[tenant][reference]
        if not isinstance(profile, dict) or not account or profile.get("account_ref") != account:
            raise SupplierError(_NO_CREDENTIAL)
        for name in ("app_id", "access_key", "secret_key"):
            value = profile[name]
            if not isinstance(value, str) or not value.strip() or not value.isprintable():
                raise SupplierError(_NO_CREDENTIAL)
            if name != "secret_key" and (not value.isascii() or re.search(r'["\\, ]', value)):
                raise SupplierError(_NO_CREDENTIAL)
        currency = profile.get("currency")
        multiple = profile.get("multiple")
        if currency is not None and (not isinstance(currency, str) or not re.fullmatch("[A-Z]{3}", currency)):
            raise SupplierError(_NO_CREDENTIAL)
        if multiple is not None and (type(multiple) is not int or not 1 <= multiple <= _MAX_INT):
            raise SupplierError(_NO_CREDENTIAL)
        return profile
    except (ValueError, KeyError, TypeError, RecursionError):
        raise SupplierError(_NO_CREDENTIAL) from None


def _address(profile: dict[str, Any]) -> dict[str, str]:
    address = profile.get("shipping_address")
    if (
        profile.get("ordering_enabled") is not True
        or profile.get("stock_fee_policy_verified") is not True
        or not profile.get("currency")
        or not profile.get("multiple")
        or not isinstance(address, dict)
        or not _ADDRESS_REQUIRED.issubset(address)
    ):
        raise SupplierError(_DISABLED)
    for key, value in address.items():
        if (
            not isinstance(value, str)
            or not value.strip()
            or not value.isprintable()
            or len(value) > _ADDRESS_LIMITS.get(key, 0)
        ):
            raise SupplierError(_DISABLED)
    return address.copy()


def _failure(status: int, reason: Any = None) -> SupplierError:
    if status == 409 and reason == "COMP-ORDER-00040":
        return SupplierError("SUPPLIER_PENDING")
    if 500 <= status < 600:
        return SupplierError("SUPPLIER_UNAVAILABLE")
    codes = {
        400: "SUPPLIER_REJECTED",
        401: "SUPPLIER_UNAUTHORIZED",
        403: "SUPPLIER_FORBIDDEN",
        422: "SUPPLIER_REJECTED",
        429: "SUPPLIER_RATE_LIMITED",
    }
    return SupplierError(codes.get(status, _BAD_RESPONSE))


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SupplierError(_BAD_RESPONSE)
    return value


def _rows(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
        raise SupplierError(_BAD_RESPONSE)
    return value


async def _response(response: httpx.Response) -> Any:
    if response.status_code != 200:
        raise _failure(response.status_code)
    raw = bytearray()
    async for chunk in response.aiter_bytes():
        if len(raw) + len(chunk) > 4 * 1024 * 1024:
            raise SupplierError(_BAD_RESPONSE)
        raw.extend(chunk)
    try:
        data = _object(json.loads(raw, parse_float=Decimal, object_pairs_hook=_unique_keys))
    except (ValueError, InvalidOperation, RecursionError):
        raise SupplierError(_BAD_RESPONSE) from None
    code = data.get("code")
    if type(code) is not int:
        raise SupplierError(_BAD_RESPONSE)
    if code != 200:
        raise _failure(code, data.get("errorCode"))
    if data.get("success") is not True or data.get("errorCode") is not None:
        raise SupplierError(_BAD_RESPONSE)
    return data.get("data")


def _text(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or "\x00" in value or re.search(r"[\ud800-\udfff]", value):
        raise SupplierError(_BAD_RESPONSE)
    return value or None


def _code(value: Any, error: str = _BAD_RESPONSE) -> str:
    if not isinstance(value, str) or not _CODE.fullmatch(value):
        raise SupplierError(error)
    return value


def _quantity(value: Any) -> str | None:
    if value is None:
        return None
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise SupplierError(_BAD_RESPONSE)
    return str(value)


def _price(value: Any) -> str:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,38}(?:\.[0-9]{1,38})?", value):
        value = Decimal(value)
    if type(value) is int:
        value = Decimal(value)
    if (
        not isinstance(value, Decimal)
        or not value.is_finite()
        or value < 0
        or not -38 <= int(value.as_tuple().exponent) <= 38
    ):
        raise SupplierError(_BAD_RESPONSE)
    return format(value, "f")


def _prices(value: Any) -> list[dict[str, str | None]]:
    result = []
    last = -1
    for item in _rows(value if value is not None else []):
        lower, upper = item.get("startQuantity"), item.get("endQuantity")
        if type(lower) is not int or type(upper) is not int or lower <= last or (upper != -1 and upper < lower):
            raise SupplierError(_BAD_RESPONSE)
        last = upper if upper != -1 else 2**63 - 1
        result.append(
            {
                "minimum": _quantity(lower),
                "maximum": None if upper == -1 else _quantity(upper),
                "unit_price": _price(item.get("unitPrice")),
            }
        )
    return result


def _part(item: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    model = _text(item.get("componentModel"))
    minimum = _quantity(item.get("leastNumber"))
    return {
        "code": _code(item.get("componentCode")),
        "name": _text(item.get("description")) or model,
        "model": model,
        "package": _text(item.get("componentSpecification")),
        "brand": _text(item.get("componentBrandEn")),
        "unit": "PCS",
        "stock": _quantity(item.get("stockCount")),
        "presale": _quantity(item.get("canPresaleNumber")),
        "pack_qty": _quantity(item.get("encapsulationNumber")),
        "minimum_qty": "1" if minimum == "0" else minimum,
        # A full reel is not necessarily an order increment. Neither increment nor currency is in the lookup.
        "multiple": _quantity(profile.get("multiple")),
        "currency": profile.get("currency"),
        "prices": _prices(item.get("priceRanges")),
    }


def _balance(item: dict[str, Any]) -> dict[str, Any]:
    holdings = {
        "jlcpcb_parts": _quantity(item.get("jlcpcbParts")),
        "global_sourcing_parts": _quantity(item.get("globalSourcingParts")),
        "consigned_parts": _quantity(item.get("consignedParts")),
        "idle_stock": _quantity(item.get("idleStock")),
    }
    total = None if None in holdings.values() else str(sum(int(v) for v in holdings.values() if v is not None))
    return {"code": _code(item.get("componentCode")), "quantity": total, **holdings, "reserved": None, "usable": None}


def _order_lines(orders: Any) -> list[dict[str, Any]]:
    lines = []
    for order in _rows(orders):
        number, status = order.get("presaleOrderNo"), order.get("orderStatus")
        if not isinstance(number, str) or not _REFERENCE.fullmatch(number):
            raise SupplierError(_BAD_RESPONSE)
        for line in _rows(order.get("goods")):
            goods, price = line.get("goodsStatus"), line.get("unitPrice")
            lines.append(
                {
                    "order_number": number,
                    "order_status": status if status in _ORDER else "UNKNOWN",
                    "code": _code(line.get("componentCode")),
                    "quantity": _quantity(line.get("presaleNumber")),
                    "unit_price": None if price is None else _price(price),
                    "status": _GOODS.get(goods, "UNKNOWN") if type(goods) is int else "UNKNOWN",
                }
            )
    return lines


class JLCPCB:
    def __init__(
        self,
        account_ref: str,
        credential_ref: str,
        tenant_id: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._binding = (str(tenant_id), credential_ref, account_ref)
        self._settings = _profile(*self._binding)
        self._transport = transport

    async def _post(self, path: str, payload: dict[str, Any]) -> Any:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        async with httpx.AsyncClient(
            transport=self._transport, trust_env=False, follow_redirects=False, timeout=5
        ) as client:
            try:
                async with asyncio.timeout(12):
                    return await self._send(client, path, body)
            except TimeoutError:
                raise SupplierError("SUPPLIER_TIMEOUT") from None

    async def _send(self, client: httpx.AsyncClient, path: str, body: bytes) -> Any:
        # Only read operations can be retried. A creation timeout may hide a successful purchase.
        retry = path != _CREATE
        while True:
            if _profile(*self._binding) != self._settings:
                raise SupplierError(_NO_CREDENTIAL)
            nonce = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(32))
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Accept-Encoding": "identity",
                "Authorization": _authorization(self._settings, path, body, int(time.time()), nonce),
            }
            try:
                async with client.stream("POST", _ORIGIN + path, headers=headers, content=body) as response:
                    return await _response(response)
            except httpx.TimeoutException:
                error = SupplierError("SUPPLIER_TIMEOUT")
            except httpx.HTTPError:
                error = SupplierError("SUPPLIER_UNAVAILABLE")
            except SupplierError as exc:
                error = exc
            if not retry or error.code not in ("SUPPLIER_TIMEOUT", "SUPPLIER_UNAVAILABLE"):
                raise error
            retry = False
            await asyncio.sleep(0.25)

    async def parts(self, codes: list[str]) -> list[dict[str, Any]]:
        if not 1 <= len(codes) <= 1000 or len({_code(c, _BAD_REQUEST) for c in codes}) != len(codes):
            raise SupplierError(_BAD_REQUEST)
        data = _rows(await self._post(_API + "/component/getComponentDetailByCode", {"componentCodes": codes}))
        if not data:
            # The supplier returns [] for both internal query failures and no matches.
            raise SupplierError("SUPPLIER_UNCONFIRMED")
        matches = {_code(row.get("componentCode")): _part(row, self._settings) for row in data}
        if len(matches) != len(data) or matches.keys() - set(codes):
            raise SupplierError(_BAD_RESPONSE)
        return [matches[c] for c in codes if c in matches]

    async def balances(self, page: int, page_size: int) -> dict[str, Any]:
        if (
            type(page) is not int
            or type(page_size) is not int
            or not 1 <= page <= _MAX_INT
            or not 1 <= page_size <= 100
        ):
            raise SupplierError(_BAD_REQUEST)
        payload = {"currentPage": page, "pageSize": page_size}
        data = _rows(await self._post(_API + "/component/getPrivateComponentLibrary", payload))
        items = [_balance(item) for item in data]
        if len(items) > page_size or len({item["code"] for item in items}) != len(items):
            raise SupplierError(_BAD_RESPONSE)
        return {
            "page": page,
            "page_size": page_size,
            "next_page": page + 1 if len(items) == page_size else None,
            "items": items,
        }

    def prepare_order(self, lines: list[dict[str, Any]]) -> dict[str, Any]:
        address = _address(self._settings)
        if not 1 <= len(lines) <= 200:
            raise SupplierError(_BAD_REQUEST)
        items = []
        seen: set[str] = set()
        for line in lines:
            code = _code(line.get("code"), _BAD_REQUEST)
            quantity = str(line.get("quantity"))
            if code in seen or not re.fullmatch(r"[0-9]{1,10}(?:\.0+)?", quantity):
                raise SupplierError(_BAD_REQUEST)
            number = int(quantity.split(".")[0])
            if not 1 <= number <= _MAX_INT or number % self._settings["multiple"]:
                raise SupplierError(_BAD_REQUEST)
            seen.add(code)
            items.append({"presaleType": "stock", "componentCode": code, "presaleNumber": number})
        return {"shippingAddress": address, "items": items}

    async def submit(self, payload: dict[str, Any]) -> dict[str, Any]:
        items = payload.get("items")
        if not isinstance(items, list) or not all(
            isinstance(x, dict) and type(x.get("presaleNumber")) is int for x in items
        ):
            raise SupplierError(_BAD_REQUEST)
        lines = [{"code": x.get("componentCode"), "quantity": x["presaleNumber"]} for x in items]
        checked = self.prepare_order(lines)
        if checked != payload:
            raise SupplierError(_BAD_REQUEST)
        data = _object(await self._post(_CREATE, checked))
        batch = data.get("batchNum")
        if not isinstance(batch, str) or not _REFERENCE.fullmatch(batch) or data.get("status") != "CREATING":
            raise SupplierError(_BAD_RESPONSE)
        return {"batch_number": batch, "status": "CREATING"}

    async def order(self, batch_number: str) -> dict[str, Any]:
        if not isinstance(batch_number, str) or not _REFERENCE.fullmatch(batch_number):
            raise SupplierError(_BAD_REQUEST)
        data = _object(await self._post(_API + "/smtComponent/order/detail", {"batchNum": batch_number}))
        if data.get("batchNum") != batch_number:
            raise SupplierError(_BAD_RESPONSE)
        status = data.get("batchStatus")
        return {
            "batch_number": batch_number,
            "status": status if status in _BATCH else "UNKNOWN",
            "lines": _order_lines(data.get("orders")),
        }
