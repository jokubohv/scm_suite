"""USPS Tracking 3.2 and UPS Track v1. Retain no descriptions, addresses or recipient names."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import UTC, date, datetime
from typing import Any
from uuid import uuid4

from app.modules.procurement.carrier_http import CarrierHTTP, Scan, Snapshot, TrackingError


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TrackingError("INVALID_RESPONSE")
    return value


def _rows(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise TrackingError("INVALID_RESPONSE")
    return value


def _single(value: Any) -> dict[str, Any]:
    rows = _rows(value)
    if not rows:
        raise TrackingError("NOT_FOUND")
    if len(rows) != 1:
        raise TrackingError("AMBIGUOUS")
    return rows[0]


def _match(value: Any, number: str) -> None:
    if not isinstance(value, str) or value.replace(" ", "").upper() != number:
        raise TrackingError("INVALID_RESPONSE")


def _date(value: Any) -> date | None:
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return None


def _instant(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            instant = datetime.fromisoformat(value)
            if instant.tzinfo:
                return instant.astimezone(UTC)
        except (ValueError, OverflowError):
            pass
    return None


def _snapshot(
    status: str, eta: date | None, events: Iterable[tuple[str, datetime | None]], *, same_detail: bool
) -> Snapshot:
    # Both APIs list scans newest first. Never give today's status an unrelated prior scan's time.
    scans = []
    at = None
    for index, (state, instant) in enumerate(events):
        if instant is not None:
            if index == 0 and same_detail and state == status:
                at = instant
            scans.append(Scan(state, instant))
    return Snapshot(status, at, eta, tuple(scans))


def _usps_status(value: Any) -> str:
    if not isinstance(value, str):
        return "UNKNOWN"
    # Only the status label is authoritative. A status summary may mention prior delivery attempts.
    label = value.partition(",")[0].strip().lower()
    if label in {"delivered", "picked up by individual"}:
        return "DELIVERED"
    if label == "returned to sender":
        return "RETURNED"
    if label == "out for delivery":
        return "OUT_FOR_DELIVERY"
    if label in {"pre-shipment", "pre-shipment info sent to usps", "shipping label created"}:
        return "LABEL_CREATED"
    if label in {
        "alert",
        "exception",
        "delivery attempted",
        "delivery status not updated",
        "notice left",
        "no access to delivery location",
        "insufficient address",
        "no such number",
        "return to sender",
        "available for pickup",
        "awaiting delivery scan",
    }:
        return "EXCEPTION"
    if label in {
        "in transit",
        "in transit to next facility",
        "accepted",
        "delivered to agent for final delivery",
        "usps in possession of item",
        "arrived at post office",
        "arrived at usps facility",
        "departed usps facility",
        "arrived at usps regional facility",
        "departed usps regional facility",
        "moving through network",
        "preparing for delivery",
    }:
        return "IN_TRANSIT"
    return "UNKNOWN"


async def usps(http: CarrierHTTP, profile: dict[str, str], number: str) -> Snapshot:
    if not re.fullmatch("[A-Z0-9]{4,34}", number):
        raise TrackingError("INVALID_REQUEST")
    token = await http.oauth("https://apis.usps.com/oauth2/v3/token", profile, "json")
    body = await http.json(
        "POST",
        "https://apis.usps.com/tracking/v3r2/tracking",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        json=[{"trackingNumber": number}],
    )
    package = _single(body)
    _match(package.get("trackingNumber"), number)
    if "error" in package:
        raise TrackingError("REJECTED")
    events = _rows(package.get("trackingEvents", []))
    latest = events[0].get("eventType") if events else None
    current = package.get("status") or package.get("statusCategory") or latest
    if not isinstance(current, str) or not current:
        raise TrackingError("INVALID_RESPONSE")
    status = _usps_status(current)
    dates = _object(package.get("deliveryDateExpectation", {}))
    eta = _date(dates.get("predictedDeliveryDate")) or _date(dates.get("expectedDeliveryDate"))
    return _snapshot(
        status,
        eta,
        (
            (
                _usps_status(event.get("eventType")),
                _instant(event.get("GMTTimestamp")) or _instant(event.get("eventTimestamp")),
            )
            for event in events
        ),
        same_detail=isinstance(latest, str) and current.casefold() == latest.casefold(),
    )


def _ups_status(status: dict[str, Any]) -> str:
    kind = status.get("type")
    if not isinstance(kind, str):
        return "UNKNOWN"
    if kind == "I" and status.get("code") in ("OT", "RK", "RL", "YF", "2K"):
        return "OUT_FOR_DELIVERY"
    return {"D": "DELIVERED", "I": "IN_TRANSIT", "X": "EXCEPTION", "M": "LABEL_CREATED", "P": "IN_TRANSIT"}.get(
        kind, "UNKNOWN"
    )


def _ups_time(event: dict[str, Any]) -> datetime | None:
    # UPS may omit the leading zero from its HHMMSS field. Local times need an explicit offset.
    for day, clock, offset in (
        (event.get("gmtDate"), event.get("gmtTime"), "Z"),
        (event.get("date"), event.get("time"), event.get("gmtOffset")),
    ):
        if (
            isinstance(day, str)
            and isinstance(clock, str)
            and isinstance(offset, str)
            and re.fullmatch(r"[0-9]{5,6}", clock)
        ):
            parsed = _instant(f"{day}T{clock.zfill(6)}{offset}")
            if parsed:
                return parsed
    return None


async def ups(http: CarrierHTTP, profile: dict[str, str], number: str) -> Snapshot:
    if not re.fullmatch("[A-Z0-9]{7,34}", number):
        raise TrackingError("INVALID_REQUEST")
    token = await http.oauth("https://onlinetools.ups.com/security/v1/oauth/token", profile, "basic")
    body = await http.json(
        "GET",
        f"https://onlinetools.ups.com/api/track/v1/details/{number}",
        headers={
            "Authorization": f"Bearer {token}",
            "transId": uuid4().hex,
            "transactionSrc": "SCM",
            "Accept": "application/json",
        },
    )
    shipment = _single(_object(_object(body).get("trackResponse")).get("shipment"))
    if "inquiryNumber" in shipment:
        _match(shipment["inquiryNumber"], number)
    package = _single(shipment.get("package", []))
    _match(package.get("trackingNumber"), number)
    events = _rows(package.get("activity", []))
    latest = _object(events[0].get("status", {})) if events else {}
    current = _object(package.get("currentStatus", latest))
    if not current:
        raise TrackingError("INVALID_RESPONSE")
    status = _ups_status(current)
    dates = {
        row["type"]: _date(row.get("date"))
        for row in _rows(package.get("deliveryDate", []))
        if row.get("type") in ("SDD", "RDD")
    }
    return _snapshot(
        status,
        dates.get("RDD") or dates.get("SDD"),
        ((_ups_status(_object(event.get("status", {}))), _ups_time(event)) for event in events),
        same_detail=current.get("code") == latest.get("code"),
    )
