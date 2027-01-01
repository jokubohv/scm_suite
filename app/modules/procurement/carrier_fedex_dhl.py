"""FedEx Basic Integrated Visibility v1 and DHL Shipment Tracking Unified."""

from datetime import date, datetime
from typing import Any

from app.modules.procurement.carrier_http import (
    CarrierHTTP,
    Scan,
    Snapshot,
    TrackingError,
    as_object,
    as_rows,
    aware_instant,
    one_result,
)

_FEDEX = {
    "OC": "LABEL_CREATED",
    **dict.fromkeys(("PU", "IP", "DO", "IT", "AF", "AR", "DP", "TR", "PM", "AC", "CP", "CC"), "IN_TRANSIT"),
    "OD": "OUT_FOR_DELIVERY",
    "DL": "DELIVERED",
    # RS means returning to shipper and RT is a request, neither confirms a completed return.
    **dict.fromkeys(("DE", "DD", "SE", "CD", "CA", "PD", "RS", "RT"), "EXCEPTION"),
}
_DHL = {"pre-transit": "LABEL_CREATED", "transit": "IN_TRANSIT", "delivered": "DELIVERED", "failure": "EXCEPTION"}


def _identity(value: Any, number: str) -> None:
    if not isinstance(value, str) or not value.isascii() or value.upper() != number:
        raise TrackingError("AMBIGUOUS")


def _status(mapping: dict[str, str], value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise TrackingError("INVALID_RESPONSE")
    return mapping.get(value, "UNKNOWN")


def _eta(value: Any) -> date | None:
    # Retain the carrier's calendar day even when the instant lies on another UTC day.
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).date()
        except (ValueError, OverflowError):
            pass
    return None


async def fedex(http: CarrierHTTP, profile: dict[str, str], number: str) -> Snapshot:
    token = await http.oauth("https://apis.fedex.com/oauth/token", profile, "form")
    body = await http.json(
        "POST",
        "https://apis.fedex.com/track/v1/trackingnumbers",
        headers={"Authorization": f"Bearer {token}"},
        json={"trackingInfo": [{"trackingNumberInfo": {"trackingNumber": number}}], "includeDetailedScans": True},
    )
    output = as_object(as_object(body).get("output"))
    group = one_result(output.get("completeTrackResults"))
    _identity(group.get("trackingNumber"), number)
    package = one_result(group.get("trackResults"))
    # FedEx can report individual tracking errors inside a successful HTTP response.
    if "error" in package:
        code = as_object(package["error"]).get("code")
        if isinstance(code, str) and code in (
            "TRACKING.TRACKINGNUMBER.NOTFOUND",
            "TRACKING.DATA.NOTFOUND",
            "TRACKING.DATA.NOTFOUND.404",
        ):
            raise TrackingError("NOT_FOUND")
        raise TrackingError("INVALID_RESPONSE")
    _identity(as_object(package.get("trackingNumberInfo")).get("trackingNumber"), number)
    latest = as_object(package.get("latestStatusDetail"))
    status = _status(_FEDEX, latest.get("derivedCode") or latest.get("code"))
    events = []
    for scan in as_rows(package.get("scanEvents", [])):
        when = aware_instant(scan.get("date"))
        if when is not None:
            events.append(Scan(_status(_FEDEX, scan.get("eventType") or scan.get("derivedStatusCode")), when))
    at = max((event.at for event in events if event.status == status), default=None)
    eta = None
    for entry in as_rows(package.get("dateAndTimes", [])):
        if entry.get("type") == "ESTIMATED_DELIVERY":
            eta = _eta(entry.get("dateTime"))
        elif status == "DELIVERED" and entry.get("type") == "ACTUAL_DELIVERY":
            at = aware_instant(entry.get("dateTime")) or at
    return Snapshot(status, at, eta, tuple(events))


async def dhl(http: CarrierHTTP, profile: dict[str, str], number: str) -> Snapshot:
    body = await http.json(
        "GET",
        "https://api-eu.dhl.com/track/shipments",
        headers={"DHL-API-Key": profile["api_key"]},
        params={"trackingNumber": number},
    )
    shipment = one_result(as_object(body).get("shipments"))
    _identity(shipment.get("id"), number)
    returning = shipment.get("returnFlag", False)
    if not isinstance(returning, bool):
        raise TrackingError("INVALID_RESPONSE")
    # DHL may report a parcel delivered back to its original sender.
    codes = {**_DHL, "delivered": "RETURNED"} if returning else _DHL
    # Delayed pre-transit events may arrive after delivery. Trust the current status.
    latest = as_object(shipment.get("status"))
    events = tuple(
        Scan(_status(codes, row.get("statusCode")), when)
        for row in as_rows(shipment.get("events", []))
        if (when := aware_instant(row.get("timestamp"))) is not None
    )
    return Snapshot(
        _status(codes, latest.get("statusCode")),
        aware_instant(latest.get("timestamp")),
        _eta(shipment.get("estimatedTimeOfDelivery")),
        events,
    )
