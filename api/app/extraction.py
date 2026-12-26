"""Turns a PDF into an Invoice. A model reads it when one is available; otherwise a rules reader
handles text PDFs. Either way the key values must be found in the PDF's own text layer."""

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO

from pydantic import BaseModel
from pypdf import PdfReader

from . import llm
from .matching import norm_number
from .models import Finding, Invoice, Line
from .safety import suspicious

PROMPT = "extract_v1"
MONEY = r"-?[\d,]+\.\d{2}"


class Unreadable(Exception):
    pass


class DraftLine(BaseModel):
    sku: str | None
    description: str
    hsn: str | None
    qty: str
    unit_price: str
    gst_rate: str
    amount: str


class Draft(BaseModel):
    """What the model fills in. Strings only, so nothing is rounded before Python sees it."""

    invoice_number: str | None
    invoice_date: str | None
    po_number: str | None
    vendor_name: str | None
    vendor_gstin: str | None
    buyer_gstin: str | None
    bank_account: str | None
    ifsc: str | None
    lines: list[DraftLine]
    taxable: str | None
    cgst: str | None
    sgst: str | None
    igst: str | None
    total: str | None
    other_text: str | None


def number(value: str | None, default: str | None = None) -> Decimal:
    cleaned = re.sub(r"[₹,%\s]|Rs\.?|INR", "", value or "") or default
    try:
        d = Decimal(cleaned or "")
    except InvalidOperation as e:
        raise Unreadable(f"not a number: {value!r}") from e
    if not d.is_finite() or abs(d) > Decimal("1e12"):
        raise Unreadable(f"number out of range: {value!r}")
    return d


def parse_date(value: str | None) -> date | None:
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y"):
        try:
            return datetime.strptime((value or "").strip(), fmt).date()
        except ValueError:
            continue
    return None


def _tidy(value: str | None) -> str | None:
    return re.sub(r"\s+", "", value).upper() or None if value else None


def to_invoice(d: Draft) -> Invoice:
    if not d.invoice_number or not d.total:
        raise Unreadable("invoice number or total is missing")
    return Invoice(
        invoice_number=d.invoice_number.strip(), invoice_date=parse_date(d.invoice_date),
        po_number=(d.po_number or "").strip() or None, vendor_name=(d.vendor_name or "Unknown supplier").strip(),
        vendor_gstin=_tidy(d.vendor_gstin), buyer_gstin=_tidy(d.buyer_gstin),
        bank_account=_tidy(d.bank_account), ifsc=_tidy(d.ifsc),
        lines=[Line(sku=(x.sku or "").strip() or None, description=x.description.strip(), hsn=_tidy(x.hsn),
                    qty=number(x.qty), unit_price=number(x.unit_price), gst_rate=number(x.gst_rate),
                    amount=number(x.amount)) for x in d.lines],
        taxable=number(d.taxable), cgst=number(d.cgst, "0"), sgst=number(d.sgst, "0"),
        igst=number(d.igst, "0"), total=number(d.total))


def pdf_text(pdf: bytes, max_pages: int) -> str:
    try:
        reader = PdfReader(BytesIO(pdf))
        if reader.is_encrypted:
            raise Unreadable("the PDF is password protected")
        if len(reader.pages) > max_pages:
            raise Unreadable(f"the PDF has more than {max_pages} pages")
        return "\n".join(p.extract_text(extraction_mode="layout") for p in reader.pages)
    except Unreadable:
        raise
    except Exception as e:
        raise Unreadable("the PDF could not be opened") from e


# Rules reader --------------------------------------------------------------------------------

LABELS = {
    "invoice_number": r"(?:invoice (?:no|number)|bill no)\.?",
    "invoice_date": r"(?:invoice date|dated)",
    "po_number": r"(?:po number|your order ref|purchase order)",
    "vendor_gstin": r"(?:supplier gstin|our gstin/uin)",
    "buyer_gstin": r"(?:buyer gstin|party gstin)",
    "bank_account": r"bank account",
    "ifsc": r"ifsc",
}
COLUMNS = {
    "sku": ("item",), "description": ("description", "particulars"), "hsn": ("hsn",), "qty": ("qty",),
    "unit_price": ("rate",), "gst_rate": ("gst%",), "amount": ("amount", "value"),
}


def read_with_rules(text: str) -> Draft:
    rows = [r for r in text.splitlines() if r.strip()]
    if len(text.strip()) < 40:
        raise Unreadable("no text layer (probably a scan)")
    got: dict = dict.fromkeys(Draft.model_fields)
    got["vendor_name"], got["lines"] = rows[0].strip(), []
    for key, label in LABELS.items():
        m = re.search(rf"{label}\s*:[ \t]*(\S+)", text, re.I)
        got[key] = m[1] if m else None
    if got["po_number"] and not re.search(r"\d", got["po_number"]):
        got["po_number"] = None
    for key, label in {"taxable": "taxable value", "cgst": "cgst", "sgst": "sgst", "igst": "igst",
                       "total": "(?:grand )?total"}.items():
        m = re.search(rf"^\s*{label}\s+({MONEY})\s*$", text, re.I | re.M)
        got[key] = m[1] if m else None
    order: list[str] = []
    for row in rows:
        cells = re.split(r"\s{2,}", row.strip())
        names = [next((k for k, v in COLUMNS.items() if c.lower() in v), None) for c in cells]
        if len(cells) >= 5 and all(names):
            order = names
        elif order and re.match(r"\s*taxable", row, re.I):
            break
        elif order and len(cells) == len(order):
            got["lines"].append(DraftLine(**{"sku": None, **dict(zip(order, cells, strict=True))}))
        elif order and len(cells) == 1 and got["lines"]:
            got["lines"][-1].description += " " + cells[0]
        elif order:
            raise Unreadable(f"could not read this row: {row.strip()[:80]}")
    return Draft(**got)


# Both readers --------------------------------------------------------------------------------

def grounding(inv: Invoice, text: str) -> list[Finding]:
    """Flags values the reader returned that are not printed in the PDF's text."""
    if len(text.strip()) < 40:
        return [Finding(code="NO_TEXT_LAYER", severity="review", title="Scanned document",
                        detail="The values were read from an image and could not be cross-checked. "
                               "Compare them with the document.")]
    flat, digits = norm_number(text), text.replace(",", "")
    checks = {"invoice number": (inv.invoice_number, norm_number(inv.invoice_number) in flat),
              "total": (str(inv.total), f"{inv.total:.2f}" in digits)}
    for label, value in {"supplier GSTIN": inv.vendor_gstin, "PO number": inv.po_number,
                         "bank account": inv.bank_account}.items():
        if value:
            checks[label] = (value, norm_number(value) in flat)
    for n, ln in enumerate(inv.lines, 1):
        checks[f"line {n} rate"] = (str(ln.unit_price), f"{ln.unit_price:.2f}" in digits)
    return [Finding(code="NOT_ON_DOCUMENT", severity="block", title=f"Could not confirm the {label}",
                    detail="This value was read from the invoice but is not in the document's text.", actual=value)
            for label, (value, ok) in checks.items() if not ok]


def extract(pdf: bytes, *, invoice_id: int | None = None, max_pages: int = 20) -> tuple[Invoice, list[Finding], str]:
    """Returns the invoice, findings about the document itself, and which reader was used."""
    text = pdf_text(pdf, max_pages)
    if llm.providers():
        ctx = llm.Ctx("extract", PROMPT, invoice_id)
        try:
            draft, engine = llm.call(ctx, lambda p: p.read(llm.prompt(PROMPT), pdf, Draft, ctx))
        except llm.AllModelsFailed:
            try:
                draft, engine = read_with_rules(text), "rules"
            except Unreadable:
                raise llm.AllModelsFailed("models failed and the rules reader could not read it") from None
    else:
        draft, engine = read_with_rules(text), "rules"
    inv = to_invoice(draft)
    findings = grounding(inv, text)
    hit = suspicious(text) or suspicious(draft.other_text or "") or suspicious(
        "\n".join(x.description for x in inv.lines))
    if hit:
        findings.append(Finding(
            code="SUSPICIOUS_TEXT", severity="block", title="Text aimed at automated systems",
            detail="The document contains wording that tries to influence software. Treat it as possible fraud.",
            actual=hit))
    return inv, findings, engine
