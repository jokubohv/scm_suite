"""Unit coverage for the shared typed tenant-setting reader (BUG-011/027/028, review m5)."""

from __future__ import annotations

from decimal import Decimal

from app.core.tenant_settings import coerce_setting_value, normalise_stored_setting


def test_boolean_coercion_handles_legacy_strings_and_native_values() -> None:
    assert coerce_setting_value("false", "boolean", True) is False
    assert coerce_setting_value("FALSE", "BOOLEAN", True) is False
    assert coerce_setting_value(" true ", "bool", False) is True
    assert coerce_setting_value(False, "boolean", True) is False
    assert coerce_setting_value(True, "boolean", False) is True
    assert coerce_setting_value("maybe", "boolean", True) is True  # invalid -> default (fail-safe)
    assert coerce_setting_value(None, "boolean", False) is False


def test_number_coercion_handles_legacy_strings() -> None:
    assert coerce_setting_value("42", "number", 0) == 42
    assert coerce_setting_value("3.5", "numeric", 0) == Decimal("3.5")
    assert coerce_setting_value("abc", "number", 7) == 7
    assert coerce_setting_value(True, "number", 7) == 7


def test_normalise_stored_setting_keeps_none_and_native_values() -> None:
    # Review m5: nullable string/text defaults (account refs) must stay JSON null, not "".
    assert normalise_stored_setting(None, "string") is None
    assert normalise_stored_setting(None, "text") is None
    assert normalise_stored_setting(None, "str") is None
    assert normalise_stored_setting(None, "json") is None
    assert normalise_stored_setting("value", "string") == "value"
    assert normalise_stored_setting(123, "string") == "123"
    assert normalise_stored_setting("false", "boolean") is False
    assert normalise_stored_setting("TRUE", "boolean") is True
    assert normalise_stored_setting("12", "number") == 12
    assert normalise_stored_setting("1.5", "numeric") == 1.5
    assert normalise_stored_setting('{"a": 1}', "json") == {"a": 1}
