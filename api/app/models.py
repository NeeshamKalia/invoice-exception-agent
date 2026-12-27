from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field


class Line(BaseModel):
    sku: str | None = None
    description: str
    hsn: str | None = None
    qty: Decimal
    unit_price: Decimal
    gst_rate: Decimal
    amount: Decimal


class Invoice(BaseModel):
    invoice_number: str
    invoice_date: date | None = None
    po_number: str | None = None
    vendor_name: str
    vendor_gstin: str | None = None
    buyer_gstin: str | None = None
    bank_account: str | None = None
    ifsc: str | None = None
    lines: list[Line]
    taxable: Decimal
    cgst: Decimal = Decimal(0)
    sgst: Decimal = Decimal(0)
    igst: Decimal = Decimal(0)
    total: Decimal
    # Found in the PDF's text by code, whatever the reader reported.
    printed_accounts: list[str] = Field(default_factory=list)
    printed_ifsc: list[str] = Field(default_factory=list)


class POLine(BaseModel):
    sku: str
    description: str
    hsn: str
    qty: Decimal
    unit_price: Decimal
    gst_rate: Decimal
    received: Decimal = Decimal(0)
    billed: Decimal = Decimal(0)


class PurchaseOrder(BaseModel):
    number: str
    vendor_id: str
    lines: list[POLine]
    # Settled invoices with a line nobody could tie to this order, so "billed" may be too low.
    unplaced: list[str] = Field(default_factory=list)


class Vendor(BaseModel):
    id: str
    name: str
    gstin: str
    bank_account: str
    ifsc: str
    phone: str | None = None
    confirmed: bool = True  # a second person agreed to add this supplier


class PastInvoice(BaseModel):
    invoice_number: str
    invoice_date: date | None = None
    total: Decimal
    status: str = "posted"


class LooseLine(BaseModel):
    """A line on a settled invoice that was never matched to an order, so nothing counts it as billed."""

    invoice_number: str | None
    sku: str | None
    description: str
    qty: Decimal
    price: Decimal


class Refs(BaseModel):
    """Everything the matcher compares an invoice with. Loaded from Postgres or from eval JSON."""

    vendor: Vendor | None = None
    po: PurchaseOrder | None = None
    po_vendor: Vendor | None = None
    history: list[PastInvoice] = Field(default_factory=list)
    # The person who uploaded the invoice also loaded this order or its receipts.
    own_records: bool = False
    # Who loaded this order or its receipts, and the lowest approval limit among them.
    loaders: list[int] = Field(default_factory=list)
    loader_limit: Decimal | None = None
    one_loader: bool = False  # one person loaded both the order and a receipt for it
    late_order: bool = False  # the order was loaded or changed after this invoice arrived
    loose: list[LooseLine] = Field(default_factory=list)
    held: bool = False


Severity = Literal["block", "review"]


class Finding(BaseModel):
    code: str
    severity: Severity
    title: str
    detail: str
    line: int | None = None
    expected: str | None = None
    actual: str | None = None
    amount: Decimal | None = None


class LineMatch(BaseModel):
    """One row of the ordered / received / invoiced comparison shown to the reviewer."""

    line: int
    description: str
    sku: str | None = None
    ordered: Decimal | None = None
    received: Decimal | None = None
    billed_before: Decimal | None = None
    invoiced: Decimal
    po_price: Decimal | None = None
    invoice_price: Decimal


class MatchResult(BaseModel):
    findings: list[Finding]
    lines: list[LineMatch]

    @property
    def clear(self) -> bool:
        return not self.findings
