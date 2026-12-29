"""If-Match checks for item-master mutation helpers (no DB required)."""

from __future__ import annotations

import uuid

import pytest

from app.api.routers.item_master.router import _version
from app.modules.item_master.errors import ItemMasterError
from app.modules.item_master.service import ItemMasterService


class _FakeService(ItemMasterService):
    def __init__(self, versions: dict[str, int | None]) -> None:
        super().__init__(None, uuid.UUID("00000000-0000-0000-0000-000000000001"))  # type: ignore[arg-type]
        self._versions = versions

    async def _one(self, sql: str, **params):  # type: ignore[override]
        table = sql.split("item_master.", 1)[1].split(" ", 1)[0]
        version = self._versions.get(table)
        return None if version is None else {"version": version}


def test_malformed_if_match_is_422_validation_failed() -> None:
    with pytest.raises(ItemMasterError) as exc:
        _version("not-an-integer")
    assert exc.value.code == "VALIDATION_FAILED"
    assert exc.value.http_status == 422


def test_if_match_accepts_quoted_etag_whitespace_and_absent_value() -> None:
    assert _version(None) is None
    assert _version("") is None
    assert _version("3") == 3
    assert _version('"3"') == 3
    assert _version(' "4" ') == 4


async def test_check_extension_version_passes_when_equal_and_skips_when_absent() -> None:
    service = _FakeService({"item_category": 3, "uom": 1})
    await service._check_extension_version("item_category", id_value=uuid.uuid4(), expected_version=3)
    await service._check_extension_version("item_category", id_value=uuid.uuid4(), expected_version=None)


async def test_check_extension_version_rejects_mismatch_and_missing_row() -> None:
    service = _FakeService({"item_category": 3})
    with pytest.raises(ItemMasterError) as mismatch:
        await service._check_extension_version("item_category", id_value=uuid.uuid4(), expected_version=2)
    assert mismatch.value.code == "STALE_VERSION"
    assert mismatch.value.http_status == 412
    with pytest.raises(ItemMasterError) as missing:
        await service._check_extension_version("uom", id_value=uuid.uuid4(), expected_version=1)
    assert missing.value.code == "STALE_VERSION"
