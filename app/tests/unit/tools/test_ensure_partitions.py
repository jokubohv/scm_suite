"""No-DB unit tests for ``tools/ensure_partitions.py`` (P4-4 audit / maintenance CLI contract).

The live maintenance/routing behaviour is covered by
``app/tests/migrations/test_0036_default_partitions.py``; this module pins the CLI's pure helpers,
argument contract and safe defaults without needing Postgres.
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import date
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[4]
TOOL = ROOT / "tools" / "ensure_partitions.py"


def _load_tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ensure_partitions_under_test", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_tool_targets_all_six_partitioned_parents() -> None:
    tool = _load_tool()
    assert tool.FUNCTIONS == (
        ("costing", "costing.ensure_month_partitions(date, date)"),
        ("traceability", "traceability.ensure_month_partitions(date, date)"),
        ("platform", "platform.ensure_month_partitions(date, date)"),
        ("replenishment", "replenishment.ensure_month_partitions(date, date)"),
    )
    assert tool.PARENTS == {
        "costing": ("cost_ledger_entry", "cost_layer_consumption"),
        "traceability": ("serial_number_history",),
        "platform": ("audit_event", "outbox_event"),
        "replenishment": ("demand_history",),
    }
    assert set(tool.PARENTS) == {schema for schema, _signature in tool.FUNCTIONS}
    assert sum(len(tables) for tables in tool.PARENTS.values()) == 6


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("postgresql+asyncpg://u:p@h:5432/db", "postgresql://u:p@h:5432/db"),
        ("postgres://u:p@h:5432/db", "postgresql://u:p@h:5432/db"),
        ("postgresql://u:p@h:5432/db", "postgresql://u:p@h:5432/db"),
        ("  postgresql+asyncpg://u:p@h/db  ", "postgresql://u:p@h/db"),
    ],
)
def test_normalise_dsn_accepts_asyncpg_and_postgres_urls(raw: str, expected: str) -> None:
    assert _load_tool().normalise_dsn(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2028-01", date(2028, 1, 1)),
        ("2028-02-15", date(2028, 2, 1)),
        (" 2027-12-31 ", date(2027, 12, 1)),
    ],
)
def test_parse_month_returns_first_day_of_month(raw: str, expected: date) -> None:
    assert _load_tool().parse_month(raw) == expected


def test_add_months_handles_year_boundaries_and_negative_deltas() -> None:
    tool = _load_tool()
    assert tool.add_months(date(2027, 12, 1), 1) == date(2028, 1, 1)
    assert tool.add_months(date(2028, 1, 1), -1) == date(2027, 12, 1)
    assert tool.add_months(date(2027, 6, 1), 12) == date(2028, 6, 1)
    assert tool.add_months(date(2027, 6, 1), -13) == date(2026, 5, 1)


def test_month_range_is_inclusive_and_rejects_reversed_windows() -> None:
    tool = _load_tool()
    assert tool.month_range(date(2027, 11, 1), date(2028, 2, 1)) == [
        date(2027, 11, 1),
        date(2027, 12, 1),
        date(2028, 1, 1),
        date(2028, 2, 1),
    ]
    assert tool.month_range(date(2028, 1, 1), date(2028, 1, 1)) == [date(2028, 1, 1)]
    with pytest.raises(ValueError, match="after"):
        tool.month_range(date(2028, 2, 1), date(2028, 1, 1))


def test_default_window_is_current_plus_next_month() -> None:
    tool = _load_tool()
    assert tool._default_range(date(2026, 12, 27)) == (date(2026, 12, 1), date(2027, 1, 1))
    assert tool._default_range(date(2027, 12, 31)) == (date(2027, 12, 1), date(2028, 1, 1))


def test_cli_contract_defaults_and_flags() -> None:
    tool = _load_tool()
    parser = tool.build_parser()
    defaults = parser.parse_args([])
    assert defaults.from_month is None
    assert defaults.through_month is None
    assert defaults.dry_run is False
    assert defaults.as_json is False
    assert defaults.timeout_ms == 120_000

    parsed = parser.parse_args(
        [
            "--dsn",
            "postgresql://u:p@h/db",
            "--from-month",
            "2028-01",
            "--through-month",
            "2028-03",
            "--dry-run",
            "--json",
        ]
    )
    assert parsed.dsn == "postgresql://u:p@h/db"
    assert tool.parse_month(parsed.from_month) == date(2028, 1, 1)
    assert tool.parse_month(parsed.through_month) == date(2028, 3, 1)
    assert parsed.dry_run is True and parsed.as_json is True


def test_main_requires_a_dsn(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    tool = _load_tool()
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("ALEMBIC_DATABASE_URL", raising=False)
    assert tool.main([]) == 2
    assert "DATABASE_URL" in capsys.readouterr().err


def test_main_reports_invalid_month(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    tool = _load_tool()
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@127.0.0.1:1/never_connected")
    assert tool.main(["--from-month", "not-a-month"]) == 1
    assert "ensure_partitions failed" in capsys.readouterr().err


def test_tool_source_only_calls_maintenance_functions_not_dml() -> None:
    """The CLI contract: only the four maintenance functions create DDL; no row UPDATE/DELETE."""
    source = TOOL.read_text(encoding="utf-8")
    assert "ensure_month_partitions($1::date, $2::date)" in source
    assert "transaction_read_only = on" in source
    for statement in (
        "UPDATE costing",
        "DELETE FROM costing",
        "UPDATE traceability",
        "DELETE FROM traceability",
        "UPDATE platform",
        "DELETE FROM platform",
        "UPDATE replenishment",
        "DELETE FROM replenishment",
    ):
        assert statement not in source
