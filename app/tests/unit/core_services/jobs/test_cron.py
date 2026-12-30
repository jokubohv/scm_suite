"""Unit tests for the dependency-free UTC cron parser used by the external job scheduler (T90)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.workers.cron import CronError, cron_run_key, parse_cron


def _dt(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=UTC)


def _fires(expr: str, now: datetime, lookback_seconds: float = 60.0) -> list[datetime]:
    return parse_cron(expr).fires_in_window(now - timedelta(seconds=lookback_seconds), now)


# --------------------------------------------------------------------------- parsing ------------
def test_parse_five_and_six_field() -> None:
    five = parse_cron("*/5 * * * *")
    assert five.has_seconds is False
    assert five.seconds == frozenset({0})
    assert five.minutes == frozenset(range(0, 60, 5))
    assert five.hours == frozenset(range(24))
    assert five.days == frozenset(range(1, 32))
    assert five.months == frozenset(range(1, 13))
    assert five.weekdays == frozenset(range(7))

    six = parse_cron("*/30 * * * * *")
    assert six.has_seconds is True
    assert six.seconds == frozenset({0, 30})
    assert six.minutes == frozenset(range(60))


def test_parse_lists_ranges_steps_and_names() -> None:
    parsed = parse_cron("5,10-12,30-35/5 5,10-12,20-23 * JAN-MAR MON-FRI")
    assert parsed.minutes == frozenset({5, 10, 11, 12, 30, 35})
    assert parsed.hours == frozenset({5, 10, 11, 12, 20, 21, 22, 23})
    assert parsed.months == frozenset({1, 2, 3})
    assert parsed.weekdays == frozenset({1, 2, 3, 4, 5})
    assert parsed.seconds == frozenset({0})
    assert parse_cron("* * * * 7").weekdays == frozenset({0})  # 7 == Sunday
    assert parse_cron("* * * * 0").weekdays == frozenset({0})
    # bare value with step means value..max
    assert parse_cron("5/15 * * * *").minutes == frozenset({5, 20, 35, 50})
    # Quartz-style '?' is accepted as '*'
    assert parse_cron("0 0 ? * MON").dom_restricted is False
    assert parse_cron("0 0 1 * ?").dow_restricted is False


def test_seconds_step_60_is_not_an_error_and_fires_once_per_minute() -> None:
    parsed = parse_cron("*/60 * * * * *")
    assert parsed.seconds == frozenset({0})
    assert parsed.fires_in_window(_dt(2026, 12, 30, 22, 50, 15) - timedelta(seconds=60), _dt(2026, 12, 30, 22, 50, 15)) == [
        _dt(2026, 12, 30, 22, 50, 0)
    ]


@pytest.mark.parametrize(
    "expr",
    [
        "* * * *",
        "* * * * * * *",
        "60 * * * *",
        "* 24 * * *",
        "* * 0 * *",
        "* * 32 * *",
        "* * * 0 *",
        "* * * 13 *",
        "* * * * 8",
        "*/0 * * * *",
        "*/x * * * *",
        "5-1 * * * *",
        "a * * * *",
        "1,,2 * * * *",
        "",
        "   ",
    ],
)
def test_invalid_cron_expressions_raise_cron_error(expr: str) -> None:
    with pytest.raises(CronError):
        parse_cron(expr)


# --------------------------------------------------------------------------- matching -----------
def test_match_six_field_seconds_30() -> None:
    parsed = parse_cron("*/30 * * * * *")
    assert parsed.matches(_dt(2026, 12, 30, 12, 0, 0)) is True
    assert parsed.matches(_dt(2026, 12, 30, 12, 0, 30)) is True
    assert parsed.matches(_dt(2026, 12, 30, 12, 0, 15)) is False
    assert parsed.matches(_dt(2026, 12, 30, 12, 1, 30)) is True


def test_match_weekday_monday_and_day_of_month() -> None:
    monday = parse_cron("0 4 * * 1")
    assert monday.matches(_dt(2026, 1, 5, 4, 0)) is True   # 2026-01-05 is a Monday
    assert monday.matches(_dt(2026, 1, 6, 4, 0)) is False  # Tuesday
    assert monday.matches(_dt(2026, 1, 5, 4, 1)) is False

    first = parse_cron("0 4 1 * *")
    assert first.matches(_dt(2026, 1, 1, 4, 0)) is True
    assert first.matches(_dt(2026, 1, 2, 4, 0)) is False

    quarterly = parse_cron("0 3 1 * *")
    assert quarterly.matches(_dt(2026, 4, 1, 3, 0)) is True
    assert quarterly.matches(_dt(2026, 4, 2, 3, 0)) is False


def test_dom_and_dow_are_or_when_both_restricted() -> None:
    parsed = parse_cron("0 0 1 * 1")
    assert parsed.dom_restricted and parsed.dow_restricted
    # 2026-01-01 is a Thursday but day-of-month 1 -> matches.
    assert parsed.matches(_dt(2026, 1, 1, 0, 0)) is True
    # 2026-01-05 is a Monday -> matches.
    assert parsed.matches(_dt(2026, 1, 5, 0, 0)) is True
    # Tuesday the 6th matches neither -> no.
    assert parsed.matches(_dt(2026, 1, 6, 0, 0)) is False
    # Only DOW restricted: DOM must not independently satisfy it.
    monday = parse_cron("0 0 * * 1")
    assert monday.matches(_dt(2026, 1, 1, 0, 0)) is False  # Thursday
    assert monday.matches(_dt(2026, 1, 5, 0, 0)) is True


def test_named_month_and_weekday() -> None:
    parsed = parse_cron("0 0 * JAN MON")
    assert parsed.matches(_dt(2026, 1, 5, 0, 0)) is True   # Monday in January
    assert parsed.matches(_dt(2026, 2, 2, 0, 0)) is False  # Monday in February


# --------------------------------------------------------------------------- windows ------------
def test_fires_in_window_is_start_exclusive_end_inclusive() -> None:
    parsed = parse_cron("* * * * *")
    # Window (12:00:00, 12:01:00] contains only 12:01:00, not the excluded 12:00:00.
    assert parsed.fires_in_window(_dt(2026, 12, 30, 12, 0, 0), _dt(2026, 12, 30, 12, 1, 0)) == [
        _dt(2026, 12, 30, 12, 1, 0)
    ]
    # A sub-second start still excludes the whole second it falls in.
    assert parsed.fires_in_window(
        _dt(2026, 12, 30, 12, 0, 0) + timedelta(milliseconds=500),
        _dt(2026, 12, 30, 12, 1, 0),
    ) == [_dt(2026, 12, 30, 12, 1, 0)]
    assert parsed.fires_in_window(_dt(2026, 12, 30, 12, 1, 0), _dt(2026, 12, 30, 12, 0, 0)) == []


def test_lookback_boundary_and_restart_does_not_backfill_daily_fire() -> None:
    daily = parse_cron("0 2 * * *")
    # Just after the 02:00 fire: due within a 60s lookback.
    assert _fires("0 2 * * *", _dt(2026, 12, 30, 2, 0, 30), 60) == [_dt(2026, 12, 30, 2, 0, 0)]
    # Restart at 02:05 with a 60s lookback: the old 02:00 window is not backfilled.
    assert _fires("0 2 * * *", _dt(2026, 12, 30, 2, 5, 0), 60) == []
    # 02:00:00 exactly (inclusive end) is still due.
    assert daily.fires_in_window(_dt(2026, 12, 30, 1, 59, 1), _dt(2026, 12, 30, 2, 0, 0)) == [
        _dt(2026, 12, 30, 2, 0, 0)
    ]


def test_every_minute_job_reseeds_same_fire_dedupes_by_bucket_not_new_fires() -> None:
    # At 12:00:59 the every-minute job's only in-window fire is 12:00:00 (same bucket as at 12:00:01).
    assert _fires("* * * * *", _dt(2026, 12, 30, 12, 0, 1)) == [_dt(2026, 12, 30, 12, 0, 0)]
    assert _fires("* * * * *", _dt(2026, 12, 30, 12, 0, 59)) == [_dt(2026, 12, 30, 12, 0, 0)]
    # At 12:01:00.5 the window rolls to the next minute's bucket.
    assert _fires("* * * * *", _dt(2026, 12, 30, 12, 1, 0) + timedelta(milliseconds=500)) == [
        _dt(2026, 12, 30, 12, 1, 0)
    ]


def test_every_30_seconds_cron_in_60s_lookback_is_bounded_to_window() -> None:
    fires = _fires("*/30 * * * * *", _dt(2026, 12, 30, 22, 50, 15), 60)
    assert fires == [_dt(2026, 12, 30, 22, 49, 30), _dt(2026, 12, 30, 22, 50, 0)]
    # Small lookback only sees the fire inside it.
    assert _fires("*/30 * * * * *", _dt(2026, 12, 30, 22, 50, 15), 10) == []


def test_every_five_minutes_window() -> None:
    assert _fires("*/5 * * * *", _dt(2026, 12, 30, 12, 0, 20)) == [_dt(2026, 12, 30, 12, 0, 0)]
    assert _fires("*/5 * * * *", _dt(2026, 12, 30, 12, 1, 0)) == []
    assert _fires("*/5 * * * *", _dt(2026, 12, 30, 12, 4, 59)) == []
    assert _fires("*/5 * * * *", _dt(2026, 12, 30, 12, 5, 0)) == [_dt(2026, 12, 30, 12, 5, 0)]


def test_month_and_year_rollover() -> None:
    fires = _fires(
        "59 23 31 12 *",
        _dt(2027, 1, 1, 0, 0, 30),
        lookback_seconds=120,
    )
    assert fires == [_dt(2026, 12, 31, 23, 59, 0)]
    # 2026-02-31 does not exist: no fire in February 2026.
    assert _fires("0 0 31 * *", _dt(2026, 2, 28, 0, 1, 0), lookback_seconds=120) == []


def test_utc_normalisation_of_aware_and_naive_datetimes() -> None:
    parsed = parse_cron("0 12 * * *")
    naive = datetime(2026, 12, 30, 12, 0, 30)
    assert parsed.fires_in_window(naive - timedelta(seconds=60), naive) == [_dt(2026, 12, 30, 12, 0, 0)]


# --------------------------------------------------------------------------- run keys -----------
def test_cron_run_key_is_deterministic_and_utc_second_bucketed() -> None:
    fire = _dt(2026, 12, 30, 22, 50, 0)
    assert cron_run_key("reporting.refresh_views", fire) == (
        "cron:reporting.refresh_views:2026-12-30T22:50:00Z"
    )
    # Sub-second precision does not change the bucket; non-UTC input normalises to UTC.
    assert cron_run_key("reporting.refresh_views", fire + timedelta(milliseconds=900)) == (
        "cron:reporting.refresh_views:2026-12-30T22:50:00Z"
    )
    tz = datetime(2026, 12, 30, 22, 50, 0, tzinfo=UTC).astimezone(
        __import__("datetime").timezone(timedelta(hours=-5))
    )
    assert cron_run_key("reporting.refresh_views", tz) == (
        "cron:reporting.refresh_views:2026-12-30T22:50:00Z"
    )
    assert len(cron_run_key("x" * 100, fire)) < 200
