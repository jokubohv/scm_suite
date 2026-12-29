"""Unit rules for the C-08 serial projection check (M-18 / C-08)."""

from __future__ import annotations

from app.modules.traceability_numbered.serial_c08 import expected_serial_state


def test_expected_state_from_positioning_event_allocation_and_intransit() -> None:
    location = "00000000-0000-0000-0000-000000000001"
    # No positioning history -> cannot derive a state (reported as missing_positioning_history).
    assert expected_serial_state(None, None) is None
    # Terminal positioning events.
    assert expected_serial_state("FULFILLED", None) == "FULFILLED"
    assert expected_serial_state("SCRAPPED", None) == "SCRAPPED"
    # A removal-only positioning event (to_location NULL) derives SCRAPPED regardless of event name
    # (negative adjustment/count variance, vendor return, receipt reversal, transfer source leg).
    assert expected_serial_state("ADJUSTED", None) == "SCRAPPED"
    assert expected_serial_state("MOVED", None) == "SCRAPPED"
    assert expected_serial_state("RETURNED", None) == "SCRAPPED"
    # Positioned events default to AVAILABLE.
    for event in ("RECEIVED", "MOVED", "RETURNED", "ADJUSTED"):
        assert expected_serial_state(event, location) == "AVAILABLE"
    # IN_TRANSIT comes from the IN_TRANSIT balance fact (no IN_TRANSIT event in SERIAL_EVENTS).
    assert expected_serial_state("MOVED", location, has_intransit=True) == "IN_TRANSIT"
    # An active serial allocation takes precedence over AVAILABLE and IN_TRANSIT.
    assert expected_serial_state("RECEIVED", location, active_allocations=1) == "COMMITTED"
    assert (
        expected_serial_state("MOVED", location, active_allocations=1, has_intransit=True)
        == "COMMITTED"
    )
    # Terminal positioning still wins over a (stale) active allocation in the derived state; the
    # checker additionally reports allocation_active_on_terminal_state.
    assert expected_serial_state("FULFILLED", None, active_allocations=1) == "FULFILLED"
    assert expected_serial_state("ADJUSTED", None, active_allocations=1) == "SCRAPPED"
