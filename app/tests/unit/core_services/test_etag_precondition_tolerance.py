"""BUG-038: every module If-Match parser tolerates proxy encoding-suffixed ETags."""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.api.routers.consigned.router import _parse_if_match as consigned_parse
from app.api.routers.costing.router import _parse_if_match as costing_parse
from app.api.routers.counts.router import _parse_if_match as counts_parse
from app.api.routers.extensions.router import _parse_if_match as extensions_parse
from app.api.routers.inventory_ledger.router import _parse_if_match as ledger_parse
from app.api.routers.item_master.router import _version as item_master_version
from app.api.routers.manufacturing.router import _parse_if_match as manufacturing_parse
from app.api.routers.platform.if_match import parse_if_match as platform_if_match_parse
from app.api.routers.platform.platform_admin import _parse_if_match as platform_admin_parse
from app.api.routers.platform.tenant_configuration import parse_if_match as tenant_configuration_parse
from app.api.routers.pricing.router import _version as pricing_version
from app.api.routers.quality.router import _parse_if_match as quality_parse
from app.api.routers.replenishment.router import _parse_if_match as replenishment_parse
from app.api.routers.traceability.router import _version as traceability_version
from app.api.routers.traceability_numbered.router import _version as numbered_version
from app.api.routers.wms.router import _parse_if_match as wms_parse
from app.core.etag import strip_etag_encoding_suffix
from app.core.repositories.config import parse_if_match as config_parse
from app.core.repositories.platform_extras import parse_version as extras_parse
from app.modules.inventory_ledger.errors import PreconditionInvalid as LedgerPreconditionInvalid
from app.modules.manufacturing.errors import PreconditionInvalid as ManufacturingPreconditionInvalid
from app.modules.procurement.preconditions import parse_if_match_header as procurement_parse
from app.modules.quality.errors import PreconditionInvalid as QualityPreconditionInvalid
from app.modules.wms.errors import PreconditionInvalid as WmsPreconditionInvalid

INVALID_ETAG_ERRORS = (
    HTTPException,
    LedgerPreconditionInvalid,
    ManufacturingPreconditionInvalid,
    QualityPreconditionInvalid,
    WmsPreconditionInvalid,
)

PARSERS = [
    ("platform.if_match", platform_if_match_parse),
    ("platform_extras.parse_version", extras_parse),
    ("config.parse_if_match", config_parse),
    ("procurement.preconditions", procurement_parse),
    ("wms", wms_parse),
    ("quality", quality_parse),
    ("costing", costing_parse),
    ("manufacturing", manufacturing_parse),
    ("replenishment", replenishment_parse),
    ("counts", counts_parse),
    ("inventory_ledger", ledger_parse),
    ("traceability", traceability_version),
    ("traceability_numbered", numbered_version),
    ("item_master", item_master_version),
    ("pricing", pricing_version),
    ("extensions", extensions_parse),
    ("consigned", consigned_parse),
    ("platform_admin", platform_admin_parse),
    ("tenant_configuration", tenant_configuration_parse),
]

ETAG_FORMS = [
    "3",
    '"3"',
    'W/"3"',
    '"3-gzip"',
    'W/"3-gzip"',
    '"3-zstd"',
    '"3-br"',
    '"3-deflate"',
    "3-gzip",
]


@pytest.mark.parametrize(("name", "parser"), PARSERS)
@pytest.mark.parametrize("header", ETAG_FORMS)
def test_all_parsers_accept_encoding_suffixed_version_etags(name: str, parser, header: str) -> None:
    assert parser(header) == 3, (name, header)


@pytest.mark.parametrize(("name", "parser"), PARSERS)
def test_absent_header_is_unconditional(name: str, parser) -> None:
    assert parser(None) is None, name


@pytest.mark.parametrize("header", ['"0-gzip"', 'W/"0-gzip"', '"-1-gzip"', '"abc-gzip"', '"3-gzipx"', '"3-"', '"3-gzip-extra"'])
@pytest.mark.parametrize(
    "parser",
    [platform_if_match_parse, wms_parse, quality_parse, manufacturing_parse, ledger_parse, tenant_configuration_parse],
)
def test_invalid_versions_still_rejected(parser, header: str) -> None:
    with pytest.raises(INVALID_ETAG_ERRORS):
        parser(header)


def test_strip_helper_only_removes_known_encoding_suffixes() -> None:
    assert strip_etag_encoding_suffix("5-gzip") == "5"
    assert strip_etag_encoding_suffix("5-zstd") == "5"
    assert strip_etag_encoding_suffix("5-br") == "5"
    assert strip_etag_encoding_suffix("5-other") == "5-other"
