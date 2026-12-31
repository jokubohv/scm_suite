"""F10/m4 waiver compatibility-setting resolution matrix (pure, no DB).

``QualityService._waiver_external_ref_enabled`` reads one tenant setting row and resolves the
effective mode. The contract pinned here:

* row absent -> ``True`` (legacy/existing tenants keep external ``approval_ref`` compatibility);
* valid boolean-ish stored value -> that value (``False`` = strict FS-00-bound mode);
* explicitly malformed stored value -> ``False`` (fail closed; never silently compat-on).
"""

from __future__ import annotations

from typing import Any

import pytest

from app.modules.quality.service import QualityService


class _Repo:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row

    async def get_setting_row(self, tenant_id: Any, key: str) -> dict[str, Any] | None:
        assert key == "waiver_external_ref_enabled"
        return self._row


async def _resolve(row: dict[str, Any] | None) -> bool:
    service = QualityService.__new__(QualityService)
    service.repository = _Repo(row)  # type: ignore[assignment]
    # Imported lazily in the method; no session needed for this pure resolution path.
    return await service._waiver_external_ref_enabled("tenant")


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        # Row absent: legacy compatibility ON.
        (None, True),
        # Native booleans across value types.
        ({"value": True, "value_type": "boolean"}, True),
        ({"value": False, "value_type": "boolean"}, False),
        ({"value": True, "value_type": "BOOLEAN"}, True),
        ({"value": False, "value_type": "json"}, False),
        ({"value": True, "value_type": "JSON"}, True),
        ({"value": True, "value_type": "text"}, True),
        ({"value": False, "value_type": "text"}, False),
        # Canonical string tokens (with whitespace/case variants).
        ({"value": "true", "value_type": "boolean"}, True),
        ({"value": " true ", "value_type": "boolean"}, True),
        ({"value": "false", "value_type": "boolean"}, False),
        ({"value": "False", "value_type": "boolean"}, False),
        ({"value": "0", "value_type": "boolean"}, False),
        ({"value": "1", "value_type": "boolean"}, True),
        ({"value": "off", "value_type": "text"}, False),
        ({"value": "on", "value_type": "text"}, True),
        # Numeric 0/1 and JSON booleans stored in json rows.
        ({"value": 0, "value_type": "boolean"}, False),
        ({"value": 1, "value_type": "boolean"}, True),
        ({"value": 0, "value_type": "json"}, False),
        ({"value": 1, "value_type": "json"}, True),
        # Explicitly malformed values fail closed (strict), never fall back to compat-on.
        ({"value": "maybe", "value_type": "boolean"}, False),
        ({"value": "maybe", "value_type": "text"}, False),
        ({"value": "maybe", "value_type": "json"}, False),
        ({"value": [], "value_type": "json"}, False),
        ({"value": {}, "value_type": "json"}, False),
        ({"value": None, "value_type": "boolean"}, False),
        ({"value": None, "value_type": "json"}, False),
        ({"value": 2, "value_type": "boolean"}, False),
        ({"value": 0.5, "value_type": "json"}, False),
    ],
)
async def test_waiver_external_ref_setting_resolution(row: dict[str, Any] | None, expected: bool) -> None:
    assert await _resolve(row) is expected


async def test_waiver_setting_absent_defaults_compat_on_but_malformed_does_not() -> None:
    # The two failure-adjacent cases explicitly: missing row = compat; malformed row = strict.
    assert await _resolve(None) is True
    assert await _resolve({"value": "not-a-bool", "value_type": "boolean"}) is False


def test_admin_tenant_settings_accepts_waiver_setting_key() -> None:
    """Operators can flip the setting through ``PUT /admin/tenant-settings/inventory/<key>``."""
    from app.api.routers.platform.rbac import _validate_setting
    from app.core.repositories.rbac import ALLOWED_SETTING_NAMESPACES

    assert "inventory" in ALLOWED_SETTING_NAMESPACES
    _validate_setting("inventory", "quality.waiver_external_ref_enabled", False, "BOOLEAN")
    _validate_setting("inventory", "quality.waiver_external_ref_enabled", True, "JSON")
