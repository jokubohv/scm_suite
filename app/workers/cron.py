"""Dependency-free UTC cron expressions for the external job scheduler (5- and 6-field).

The seeded ``platform.job_definition.cron_expr`` values use two dialects:

* 5 fields — ``minute hour day-of-month month day-of-week`` (fires at second 0);
* 6 fields — ``second minute hour day-of-month month day-of-week`` (e.g. ``*/30 * * * * *``).

Supported syntax per field: ``*``, comma lists, ranges ``a-b``, steps ``*/n`` and ``a-b/n`` (a bare
``a/n`` is read as ``a-max/n``), numeric values and month / weekday names (``JAN``..``DEC``,
``SUN``..``SAT``). ``?`` is accepted as ``*`` for day-of-month/day-of-week. Weekday ``0`` and ``7``
are both Sunday. Months are 1-12. Everything is evaluated in UTC.

Day matching follows standard cron semantics: when both day-of-month and day-of-week are restricted,
a day matches if either matches; when only one is restricted, it must match.

Due-window evaluation is bounded: :meth:`CronExpr.fires_in_window` only scans the supplied window, so
the scheduler can look back a small fixed amount for fires it missed and never backfills old windows.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

__all__ = ["CronError", "CronExpr", "parse_cron", "cron_run_key", "validate_cron"]

_MONTH_NAMES = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
_DOW_NAMES = {"SUN": 0, "MON": 1, "TUE": 2, "WED": 3, "THU": 4, "FRI": 5, "SAT": 6}
_ALL_SECONDS = frozenset(range(60))


class CronError(ValueError):
    """Raised when a cron expression cannot be parsed."""

    code = "INVALID_CRON"


def _parse_value(token: str, *, names: dict[str, int] | None = None) -> int:
    text = token.strip()
    if not text:
        raise CronError("empty cron field value")
    upper = text.upper()
    if names is not None and upper in names:
        return names[upper]
    try:
        return int(text, 10)
    except ValueError:
        raise CronError(f"invalid cron value {token!r}") from None


def _expand_field(
    token: str,
    *,
    name: str,
    minimum: int,
    maximum: int,
    names: dict[str, int] | None = None,
) -> frozenset[int]:
    text = token.strip()
    if not text:
        raise CronError(f"empty {name} field")
    values: set[int] = set()
    for part in text.split(","):
        piece = part.strip()
        if not piece:
            raise CronError(f"empty list item in {name} field {token!r}")
        step = 1
        base = piece
        if "/" in piece:
            base, step_text = piece.split("/", 1)
            base = base.strip()
            if not step_text.strip().isdigit() or int(step_text) <= 0:
                raise CronError(f"invalid step in {name} field {token!r}")
            step = int(step_text)
        if base in {"*", "?"}:
            lo, hi = minimum, maximum
        elif "-" in base:
            left, right = base.split("-", 1)
            lo = _parse_value(left, names=names)
            hi = _parse_value(right, names=names)
            if lo > hi:
                raise CronError(f"descending range in {name} field {token!r}")
        else:
            lo = _parse_value(base, names=names)
            hi = maximum if step != 1 else lo
        if lo < minimum or hi > maximum:
            raise CronError(
                f"{name} value out of range [{minimum},{maximum}] in {token!r}"
            )
        values.update(range(lo, hi + 1, step))
    if not values:
        raise CronError(f"no values selected in {name} field {token!r}")
    return frozenset(values)


@dataclass(frozen=True, slots=True)
class CronExpr:
    """Parsed cron expression (UTC, second resolution)."""

    raw: str
    seconds: frozenset[int]
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    dom_restricted: bool
    dow_restricted: bool
    has_seconds: bool

    def matches(self, moment: datetime) -> bool:
        """Return True when ``moment`` (UTC, second granularity) is a fire time."""
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        else:
            moment = moment.astimezone(UTC)
        if moment.second not in self.seconds:
            return False
        if moment.minute not in self.minutes or moment.hour not in self.hours:
            return False
        if moment.month not in self.months:
            return False
        if not self.dom_restricted and not self.dow_restricted:
            return True
        dom_ok = moment.day in self.days
        dow_ok = (moment.isoweekday() % 7) in self.weekdays  # Sunday == 0
        if self.dom_restricted and self.dow_restricted:
            return dom_ok or dow_ok
        if self.dom_restricted:
            return dom_ok
        return dow_ok

    def fires_in_window(self, start_exclusive: datetime, end_inclusive: datetime) -> list[datetime]:
        """Return every fire time in ``(start_exclusive, end_inclusive]`` in UTC order."""
        start = _as_utc(start_exclusive)
        end = _as_utc(end_inclusive)
        if end <= start:
            return []
        # First whole second strictly after start.
        first = start.replace(microsecond=0) + timedelta(seconds=1)
        if self.has_seconds:
            current = first
            step = timedelta(seconds=1)
        else:
            # 5-field expressions only fire at second 0: jump to the next minute boundary.
            minute = first.replace(second=0)
            if minute <= start:
                minute += timedelta(minutes=1)
            current = minute
            step = timedelta(minutes=1)
        fires: list[datetime] = []
        while current <= end:
            if self.matches(current):
                fires.append(current)
            current += step
        return fires

    def previous_fire(self, now: datetime, *, lookback_seconds: float) -> datetime | None:
        """Latest fire time within ``(now - lookback, now]`` or ``None`` when none is due."""
        fires = self.fires_in_window(_as_utc(now) - timedelta(seconds=lookback_seconds), now)
        return fires[-1] if fires else None


def _as_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def _is_restricted(token: str) -> bool:
    text = token.strip()
    return text not in {"*", "?"} and not text.startswith("*/")


def parse_cron(expr: str) -> CronExpr:
    """Parse a 5-field or 6-field cron expression; raises :class:`CronError` when invalid."""
    if not isinstance(expr, str):
        raise CronError("cron expression must be a string")
    fields = expr.split()
    if len(fields) == 5:
        second_token = "0"
        minute_token, hour_token, dom_token, month_token, dow_token = fields
        has_seconds = False
    elif len(fields) == 6:
        second_token, minute_token, hour_token, dom_token, month_token, dow_token = fields
        has_seconds = True
    else:
        raise CronError(f"cron expression must have 5 or 6 fields, got {len(fields)}: {expr!r}")

    seconds = _expand_field(second_token, name="second", minimum=0, maximum=59)
    minutes = _expand_field(minute_token, name="minute", minimum=0, maximum=59)
    hours = _expand_field(hour_token, name="hour", minimum=0, maximum=23)
    days = _expand_field(dom_token, name="day-of-month", minimum=1, maximum=31)
    months = _expand_field(month_token, name="month", minimum=1, maximum=12, names=_MONTH_NAMES)
    raw_weekdays = _expand_field(dow_token, name="day-of-week", minimum=0, maximum=7, names=_DOW_NAMES)
    weekdays = frozenset(0 if value == 7 else value for value in raw_weekdays)
    return CronExpr(
        raw=expr.strip(),
        seconds=seconds,
        minutes=minutes,
        hours=hours,
        days=days,
        months=months,
        weekdays=weekdays,
        dom_restricted=_is_restricted(dom_token),
        dow_restricted=_is_restricted(dow_token),
        has_seconds=has_seconds,
    )


def validate_cron(expr: str) -> CronExpr:
    """Alias for :func:`parse_cron` (kept for callers that prefer an explicit validation name)."""
    return parse_cron(expr)


def cron_run_key(job_name: str, fire_at: datetime) -> str:
    """Deterministic per-window ``run_key`` for a scheduled fire time (UTC second precision)."""
    return f"cron:{job_name}:{_as_utc(fire_at).strftime('%Y-%m-%dT%H:%M:%SZ')}"
