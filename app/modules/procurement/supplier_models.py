"""REST contracts for supplier operations. Credential material never enters a request."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.modules.item_master.tracking import ASSEMBLY_TYPES, TrackingMode, effective_mode

Handle = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
Code = Annotated[str, Field(pattern=r"^C[0-9]{1,16}$")]


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SupplierConnect(Command):
    vendor_id: UUID
    account_ref: Handle
    credential_ref: Handle


class SupplierPatch(Command):
    version: int = Field(gt=0)
    status: Literal["ENABLED", "PAUSED"] | None = None
    credential_ref: Handle | None = None
    allow_orders: bool | None = Field(default=None, strict=True)
    sync_minutes: int | None = Field(default=None, ge=15, le=10080)


class SupplierProbe(Command):
    code: Code


class SupplierConnection(BaseModel):
    id: UUID
    vendor_id: UUID
    provider: str
    account_ref: str
    status: str
    version: int
    tested_at: datetime | None
    allow_orders: bool
    sync_minutes: int | None
    next_sync_at: datetime | None


class SupplierTier(BaseModel):
    minimum: str
    maximum: str | None
    unit_price: str


class SupplierPart(BaseModel):
    brand: str | None = None
    code: str
    name: str | None
    model: str | None
    package: str | None
    unit: str
    pack_qty: str | None
    stock: str | None
    presale: str | None
    prices: list[SupplierTier]
    currency: str | None
    multiple: str | None
    minimum_qty: str | None


class SupplierBalance(BaseModel):
    code: str
    quantity: str | None
    usable: str | None
    reserved: str | None
    jlcpcb_parts: str | None
    global_sourcing_parts: str | None
    consigned_parts: str | None
    idle_stock: str | None


class SupplierBalances(BaseModel):
    items: list[SupplierBalance]
    page: int
    page_size: int
    next_page: int | None


CreationType = Literal["INVENTORY", "SERIALIZED", "ASSEMBLY", "OUTSOURCED"]


class SupplierMatch(SupplierProbe):
    choice: Literal["LINK", "CREATE"] | None = None
    item_type_code: CreationType | None = None
    item_category_id: UUID | None = None
    tracking_mode: TrackingMode | None = None
    item_id: UUID | None = None
    new_item_number: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]{1,64}$")

    @model_validator(mode="after")
    def choose_one(self) -> SupplierMatch:
        if (self.item_id is None) == (self.new_item_number is None):
            raise ValueError("Choose one item or a new item number")
        if self.item_id:
            if self.choice == "CREATE" or self.item_type_code or self.item_category_id or self.tracking_mode:
                raise ValueError("Linking cannot change an item's type, category or tracking")
            self.choice = "LINK"
        else:
            if self.choice == "LINK":
                raise ValueError("Linking requires an existing item")
            self.choice = "CREATE"
            self.item_type_code = self.item_type_code or "INVENTORY"
            if self.item_type_code not in ASSEMBLY_TYPES and self.tracking_mode not in (
                None,
                effective_mode(self.item_type_code),
            ):
                raise ValueError("Tracking does not match the item type")
            self.tracking_mode = self.tracking_mode or effective_mode(self.item_type_code)
        return self


class SupplierImports(Command):
    lines: list[SupplierMatch] = Field(min_length=1, max_length=100)


class SupplierApply(SupplierImports):
    preview: str = Field(min_length=64, max_length=64)


class SupplierOffer(BaseModel):
    id: UUID
    item_vendor_id: UUID
    snapshot: SupplierPart
    observed_at: datetime
    private_balance: SupplierBalance | None
    balance_at: datetime | None


class SupplierOffers(BaseModel):
    offers: list[SupplierOffer]
    next_cursor: UUID | None = None


class SupplierItem(BaseModel):
    code: str
    item_id: UUID | None
    item_type_code: str
    tracking_mode: TrackingMode
    assembly_item_id: UUID | None = None
    missing_setup: list[str]


class SupplierImported(SupplierOffers):
    items: list[SupplierItem]


class SupplierPreview(BaseModel):
    allowed_choices: list[Literal["LINK", "INVENTORY", "SERIALIZED", "ASSEMBLY", "OUTSOURCED"]]
    fulfillment: Literal["SUPPLIER_HELD_ONLY"] = "SUPPLIER_HELD_ONLY"
    items: list[SupplierItem]
    preview: str
    parts: list[SupplierPart]


class SupplierQuantity(SupplierProbe):
    quantity: int = Field(strict=True, gt=0, le=2_147_483_647)


class SupplierDraft(Command):
    lines: list[SupplierQuantity] = Field(min_length=1, max_length=100)


class SupplierLine(BaseModel):
    code: str
    item_id: UUID
    quantity: int
    unit_price: str
    currency: str
    package: str | None
    model: str | None
    brand: str | None
    pack_qty: str | None
    uom_id: UUID | None


class SupplierOrderReview(Command):
    order_id: UUID


class SupplierConfirm(SupplierOrderReview):
    preview: str = Field(pattern="^[0-9a-f]{64}$")
    expires_at: int


class SupplierQuote(SupplierConfirm):
    account_ref: str
    purchase_order_id: UUID
    lines: list[SupplierLine]
    currency: str
    total: str
    custody: Literal["SUPPLIER"] = "SUPPLIER"


class SupplierProgress(BaseModel):
    order_number: str | None = None
    order_status: str | None = None
    code: str
    quantity: str | None
    status: int | str | None = None
    unit_price: str | None = None


class SupplierOutcome(BaseModel):
    status: str | None = None
    error: str | None = None
    lines: list[SupplierProgress] = Field(default_factory=list)


class SupplierOrder(BaseModel):
    id: UUID
    connection_id: UUID
    purchase_order_id: UUID
    status: str
    batch_number: str | None
    updated_at: datetime
    outcome: SupplierOutcome


class SupplierFulfillment(BaseModel):
    order: SupplierOrder
    custody: Literal["SUPPLIER"] = "SUPPLIER"
    packages: list[str] = Field(default_factory=list)


class SupplierSyncRequest(Command):
    operation: Literal["OFFERS", "BALANCES", "ORDERS", "ALL"] = "ALL"


class SupplierSync(BaseModel):
    id: UUID
    connection_id: UUID
    status: str
    operation: str
    details: dict[str, str | int]
    created_at: datetime
    completed_at: datetime | None
