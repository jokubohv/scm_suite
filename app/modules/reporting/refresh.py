"""FS-15 reporting refresh entrypoints (job handlers + feed refresh).

Both entrypoints call SQL functions owned by the migration role and created/re-created by migration
0044 as ``SECURITY DEFINER`` with a locked ``search_path = reporting, pg_catalog``:

* ``reporting.refresh_materialized_views(p_concurrent boolean DEFAULT true)`` — refreshes the five
  reporting materialised views (V-04, V-11, V-12, V-16, V-21; concurrent when requested) and returns
  the existing per-view ``(view_name, refreshed)`` rows. It runs with the migration-role owner
  privileges required by ``REFRESH MATERIALIZED VIEW`` so the job works under the non-owner API role
  (``inventory_app``/``platform_app``); a raw REFRESH (or the old 0030 SECURITY INVOKER function)
  failed with permission denied / returned ``refreshed=false`` for every view on a production-like
  role setup (review 23 BLOCKER-1). Per-view refresh failures remain a ``refreshed=false`` row plus a
  WARNING (previous fallback semantics); an error raised by the function call itself propagates and is
  never converted into a silent false/empty success.
* ``reporting.refresh_profitability_inputs()`` — non-concurrent V-12 refresh used by the revenue feed
  inside its write transaction; it raises on any error (so the feed savepoint rolls back) and returns
  true on success.

``refresh_materialized_views`` intentionally does **not** recompute any view locally: the materialised
SQL owns the projection and the FS-09/FS-10/FS-11/FS-12/FS-13 source contexts own authoritative
calculations (V-21 is pass-through, never a local ATB formula).
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.reporting.service import ReportingError


async def refresh_materialized_views(session: AsyncSession, *, concurrent: bool = True) -> list[dict[str, object]]:
    """Refresh the five reporting materialised views via the SECURITY DEFINER function.

    Returns one ``{"view_name", "refreshed"}`` row per view (existing contract). Function-level
    errors (missing function, missing EXECUTE privilege, etc.) propagate to the caller.
    """
    result = await session.execute(
        text("SELECT view_name, refreshed FROM reporting.refresh_materialized_views(:concurrent)"),
        {"concurrent": concurrent},
    )
    rows = [dict(row._mapping) for row in result.all()]
    if not rows:
        raise ReportingError(
            "REPORT_REFRESH_FAILED",
            "reporting.refresh_materialized_views returned no rows",
            status_code=500,
        )
    return rows


async def refresh_profitability_inputs(session: AsyncSession) -> bool:
    """Refresh V-12 non-concurrently through the SECURITY DEFINER function (feed path).

    Raises ``ReportingError`` (``REPORT_REFRESH_FAILED``) if the function errors or does not report
    success, so callers roll back instead of returning success with stale profitability.
    """
    try:
        refreshed = (
            await session.execute(text("SELECT reporting.refresh_profitability_inputs()"))
        ).scalar_one()
    except SQLAlchemyError as exc:
        raise ReportingError(
            "REPORT_REFRESH_FAILED",
            f"profitability refresh failed; revenue feed rolled back: {exc}",
            status_code=500,
        ) from exc
    if refreshed is not True:
        raise ReportingError(
            "REPORT_REFRESH_FAILED",
            "profitability refresh did not complete; revenue feed rolled back",
            status_code=500,
            details={"refreshed": refreshed},
        )
    return True


__all__ = ["refresh_materialized_views", "refresh_profitability_inputs"]
