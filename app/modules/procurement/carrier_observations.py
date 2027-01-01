"""A carrier observation is associated with one unmodified shipment label."""

from __future__ import annotations

import hashlib
from datetime import date, datetime, timedelta
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field

from app.modules.procurement.carrier_http import Snapshot

Status = Literal["LABEL_CREATED", "IN_TRANSIT", "OUT_FOR_DELIVERY", "DELIVERED", "EXCEPTION", "RETURNED", "UNKNOWN"]
RETENTION = timedelta(days=7)
TERMINAL = {"DELIVERED", "RETURNED"}


def tracking_key(carrier: str, number: str) -> str:
    return hashlib.sha256(f"{carrier.strip().upper()}:{number.strip().upper()}".encode()).hexdigest()


class CarrierScan(BaseModel):
    status: Status
    at: AwareDatetime


class CarrierObservation(BaseModel):
    status: Status | None = None
    event_at: AwareDatetime | None = None
    estimated_delivery_date: date | None = None
    events: list[CarrierScan] = Field(default_factory=list)
    observed_at: AwareDatetime | None = None
    last_attempt_at: AwareDatetime
    next_poll_at: AwareDatetime | None
    error_code: str | None


def normalized(snapshot: Snapshot, previous: dict, checked: datetime) -> dict | None:
    """Reject older updates, including a stale delivered scan after a more recent exception."""
    # Undated updates can change the display state, but cannot make older evidence current.
    prior_at = previous.get("latest_dated_at") or previous.get("event_at")
    if prior_at and snapshot.at and snapshot.at < datetime.fromisoformat(prior_at):
        return None
    if previous and snapshot.status == "UNKNOWN":
        return None
    events = {(event.at, event.status) for event in snapshot.events if event.at >= checked - RETENTION}
    for entry in previous.get("events", []):
        at = datetime.fromisoformat(entry["at"])
        if at >= checked - RETENTION:
            events.add((at, entry["status"]))
    return {
        "latest_dated_at": snapshot.at.isoformat() if snapshot.at else prior_at,
        "status": snapshot.status,
        "event_at": snapshot.at.isoformat() if snapshot.at else None,
        "estimated_delivery_date": snapshot.eta.isoformat() if snapshot.eta else None,
        "events": [{"status": status, "at": at.isoformat()} for at, status in sorted(events, reverse=True)[:20]],
    }
