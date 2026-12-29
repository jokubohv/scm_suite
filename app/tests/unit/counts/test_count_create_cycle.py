"""CountCreate accepts CYCLE (API review A-08; Phase 1 contract hardening)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.api.schemas.counts import CountLineOut
from app.contracts.counts.schemas import CountCreate


def test_count_create_accepts_cycle() -> None:
    body = CountCreate(count_type="CYCLE", scope={"items": ["00000000-0000-0000-0000-000000000001"]})
    assert body.count_type == "CYCLE"


def test_count_create_rejects_unknown_type() -> None:
    with pytest.raises(ValidationError):
        CountCreate(count_type="SOMETHING_ELSE")


def test_count_line_out_exposes_capture_uom() -> None:
    from uuid import uuid4

    uom_id = uuid4()
    line = CountLineOut(id=uuid4(), uom_id=uom_id)
    assert line.uom_id == uom_id
