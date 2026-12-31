"""Per-view reporting refresh honesty (T90/T94): any ``refreshed=false`` row fails the job.

``reporting.refresh_materialized_views`` returns one ``(view_name, refreshed)`` row per reporting
view instead of raising when an individual REFRESH fails. The ``reporting.refresh_views`` handler
must surface that as a structured ``ReportingError`` (retry/FAILED + ``failed_views``) so freshness
degrades honestly, while a fully successful refresh still reports the per-view count (``refreshed=5``).
"""

from __future__ import annotations

from typing import Any

import pytest

from app.core.jobs.handlers import reporting_refresh_views_job
from app.core.jobs.types import JobContext
from app.modules.reporting.service import ReportingError

TENANT = "00000000-0000-0000-0000-0000000000aa"

ALL_VIEWS = (
    "v_inventory_turnover_inputs",
    "v_inventory_profitability_inputs",
    "v_stock_ledger_inputs",
    "v_available_to_build_inputs",
    "v_reorder_suggestions_inputs",
)


def _ctx(**payload: Any) -> JobContext:
    # refresh_materialized_views is monkeypatched in these tests; the session is never touched.
    return JobContext(
        session=None,  # type: ignore[arg-type]
        job_name="reporting.refresh_views",
        tenant_id=TENANT,
        payload=payload,
    )


async def test_mixed_refresh_rows_raise_reporting_error_with_failed_views(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows: list[dict[str, object]] = [
        {"view_name": ALL_VIEWS[0], "refreshed": True},
        {"view_name": ALL_VIEWS[1], "refreshed": False},
        {"view_name": ALL_VIEWS[2], "refreshed": True},
        {"view_name": ALL_VIEWS[3], "refreshed": False},
        {"view_name": ALL_VIEWS[4], "refreshed": True},
    ]
    calls: list[bool] = []

    async def _refresh(session: Any, *, concurrent: bool = True) -> list[dict[str, object]]:
        calls.append(concurrent)
        return rows

    monkeypatch.setattr("app.modules.reporting.refresh.refresh_materialized_views", _refresh)

    with pytest.raises(ReportingError) as excinfo:
        await reporting_refresh_views_job(_ctx(concurrent=False))

    error = excinfo.value
    assert error.code == "REPORT_REFRESH_FAILED"
    assert error.status_code == 500
    assert error.details["failed_views"] == [ALL_VIEWS[1], ALL_VIEWS[3]]
    assert error.details["views"] == rows
    assert ALL_VIEWS[1] in error.message and ALL_VIEWS[3] in error.message
    assert ALL_VIEWS[0] not in error.message
    # The handler passes the ``concurrent`` payload flag through and never returns a success envelope.
    assert calls == [False]


async def test_all_refreshed_rows_still_report_refreshed_count(monkeypatch: pytest.MonkeyPatch) -> None:
    rows: list[dict[str, object]] = [{"view_name": name, "refreshed": True} for name in ALL_VIEWS]
    calls: list[bool] = []

    async def _refresh(session: Any, *, concurrent: bool = True) -> list[dict[str, object]]:
        calls.append(concurrent)
        return rows

    monkeypatch.setattr("app.modules.reporting.refresh.refresh_materialized_views", _refresh)

    result = await reporting_refresh_views_job(_ctx())

    assert result == {"refreshed": 5, "views": rows}
    assert result["refreshed"] == len(ALL_VIEWS)
    assert calls == [True]


async def test_single_false_row_is_never_masked_as_success(monkeypatch: pytest.MonkeyPatch) -> None:
    rows: list[dict[str, object]] = [
        {"view_name": name, "refreshed": name != ALL_VIEWS[0]} for name in ALL_VIEWS
    ]

    async def _refresh(session: Any, *, concurrent: bool = True) -> list[dict[str, object]]:
        return rows

    monkeypatch.setattr("app.modules.reporting.refresh.refresh_materialized_views", _refresh)

    with pytest.raises(ReportingError) as excinfo:
        await reporting_refresh_views_job(_ctx())
    assert excinfo.value.details["failed_views"] == [ALL_VIEWS[0]]
    assert excinfo.value.details["views"] == rows


async def test_refresh_function_failure_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    """A function-level failure raised by the refresh entrypoint is not converted into a result."""

    async def _refresh(session: Any, *, concurrent: bool = True) -> list[dict[str, object]]:
        raise ReportingError("REPORT_REFRESH_FAILED", "function failed", status_code=500)

    monkeypatch.setattr("app.modules.reporting.refresh.refresh_materialized_views", _refresh)

    with pytest.raises(ReportingError) as excinfo:
        await reporting_refresh_views_job(_ctx())
    assert excinfo.value.code == "REPORT_REFRESH_FAILED"
    assert excinfo.value.message == "function failed"
