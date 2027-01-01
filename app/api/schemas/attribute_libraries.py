"""HTTP representations for the category attribute library screens."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from app.modules.manufacturing.library_catalog import Bound, GroupSelection, LibraryTemplate


class CatalogEntry(LibraryTemplate):
    code: str


class InstalledManifest(BaseModel):
    source: str
    template: LibraryTemplate
    selections: list[GroupSelection]


class InstalledLibrary(BaseModel):
    code: str
    revision: int
    is_current: bool
    created_at: datetime
    created_by: UUID | None
    manifest: InstalledManifest


class LibraryCatalog(BaseModel):
    templates: list[CatalogEntry]
    installed: list[InstalledLibrary]


class LibraryHistory(BaseModel):
    items: list[InstalledLibrary]


class CategoryImpact(BaseModel):
    id: UUID
    code: str
    name: str
    version: int


class LibraryPreview(BaseModel):
    code: str
    revision: int
    manifest: InstalledManifest
    categories: list[CategoryImpact]
    affected_items: int
    create: list[str]
    reuse: list[str]
    unchanged: bool
    preview_token: str


class LibraryReceipt(BaseModel):
    code: str
    revision: int
    created: list[str]
    reused: list[str]
    affected_items: int


class FieldSource(BaseModel):
    library_code: str
    revision: int
    group_code: str
    category_id: UUID
    inherited: bool


class EffectiveField(BaseModel):
    code: str
    name: str
    label: str
    data_type: str
    choices: list[str]
    applicable_item_types: list[str]
    unit: str | None
    is_required: bool
    minimum: Bound | None
    maximum: Bound | None
    sources: list[FieldSource]


class EffectiveAttributes(BaseModel):
    item_id: UUID | None
    category_id: UUID | None
    item_type_code: str | None
    fields: list[EffectiveField]
    missing: list[str]
    invalid: list[str]
