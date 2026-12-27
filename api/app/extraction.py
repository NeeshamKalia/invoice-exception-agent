"""Turns a PDF into an Invoice. A model reads it when one is available; otherwise a rules reader
handles text PDFs. Either way the key values must be found in the PDF's own text layer."""

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from pydantic import BaseModel

from . import llm, pdftext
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
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d %b %Y", "%d %B %Y"):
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
    result = pdftext.read(pdf, max_pages)
    if "error" in result:
        raise Unreadable(result["error"])
    return result["text"]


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
        value = r"(\S+(?: \S+)*)" if key == "invoice_date" else r"(\S+)"
        m = re.search(rf"{label}\s*:[ \t]*{value}", text, re.I)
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
    flat = norm_number(text)
    printed = {Decimal(x) for x in re.findall(r"\d+(?:\.\d+)?", re.sub(r"(?<=\d),(?=\d)", "", text))}
    checks = {"invoice number": (inv.invoice_number, norm_number(inv.invoice_number) in flat)}
    for label, value in {"supplier GSTIN": inv.vendor_gstin, "buyer GSTIN": inv.buyer_gstin,
                         "PO number": inv.po_number, "bank account": inv.bank_account}.items():
        if value:
            checks[label] = (value, norm_number(value) in flat)
    amounts = {"total": inv.total, "taxable value": inv.taxable, "CGST": inv.cgst, "SGST": inv.sgst, "IGST": inv.igst}
    for n, ln in enumerate(inv.lines, 1):
        amounts |= {f"line {n} rate": ln.unit_price, f"line {n} quantity": ln.qty, f"line {n} amount": ln.amount,
                    f"line {n} GST rate": ln.gst_rate}
        if ln.hsn:
            checks[f"line {n} HSN"] = (ln.hsn, ln.hsn in flat)
    checks |= {k: (str(v), abs(v) in printed) for k, v in amounts.items() if v}
    return [Finding(code="NOT_ON_DOCUMENT", severity="block", title=f"Could not confirm the {label}",
                    detail="This value was read from the invoice but is not in the document's text.", actual=value)
            for label, (value, ok) in checks.items() if not ok]


# Long numbers that are not bank accounts, by the word in front of them.
NOT_ACCOUNT = re.compile(r"(?:phone|mobile|mob|tel|contact|e-?way|ack|irn|cin|vehicle|lr)\b[^\d\n]{0,20}$", re.I)


def bank_details(text: str) -> tuple[list[str], list[str]]:
    """Every account number and IFSC in the text, so one the reader missed is still compared."""
    accounts = set()
    for m in re.finditer(r"(?<!\w)(?<!\d[./-])\d(?:[ -]?\d){8,17}(?![\w/]|\.\d)", text):
        digits, before = re.sub(r"\D", "", m[0]), text[max(0, m.start() - 40):m.start()]
        labelled = re.search(r"(?:a/?c|acc(?:oun)?t)\b[^\d\n]{0,25}$", before, re.I)
        if not labelled and re.search(r"[A-Za-z][/-]$", before):
            continue  # part of a code such as PO-2026-10461
        mobile = len(digits) == 10 and digits[0] in "6789"
        if labelled or not (mobile or NOT_ACCOUNT.search(before)):
            accounts.add(digits)
    codes = set(re.findall(r"\b[A-Z]{4}0[A-Z0-9]{6}\b", text.upper()))
    # Written with a gap it looks like many other things, so then it needs its label.
    codes |= {a + b for a, b in re.findall(r"IFSC[^\n]{0,20}?\b([A-Z]{4})[ -]+(0[A-Z0-9]{6})\b", text.upper())}
    return sorted(accounts), sorted(codes)


def several_invoices(text: str) -> bool:
    """One PDF must hold one invoice: anything after the first would never be checked."""
    numbers = {norm_number(x) for x in re.findall(
        r"\b(?:invoice|bill|inv)\s*(?:no|number|#)\.?\s*[:#-]?[ \t]*(\S*\d\S*)", text, re.I)}
    gstins = set(re.findall(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b", text))
    taxable = re.findall(rf"^\s*(?:total )?taxable (?:value|amount)\s+{MONEY}\s*$", text, re.I | re.M)
    totals = re.findall(rf"^\s*(?:grand |invoice )?total\s+{MONEY}\s*$", text, re.I | re.M)
    return len(numbers) > 1 or len(gstins) > 2 or len(taxable) > 1 or len(totals) > 1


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
    inv.printed_accounts, inv.printed_ifsc = bank_details(text)
    findings = grounding(inv, text)
    if several_invoices(text):
        findings.append(Finding(
            code="SEVERAL_INVOICES", severity="block", title="This file seems to hold more than one invoice",
            detail="Only the first one was read. Split the file and upload each invoice on its own."))
    hit = suspicious(text) or suspicious(draft.other_text or "") or suspicious(
        "\n".join(x.description for x in inv.lines))
    if hit:
        findings.append(Finding(
            code="SUSPICIOUS_TEXT", severity="block", title="Text aimed at automated systems",
            detail="The document contains wording that tries to influence software. Treat it as possible fraud.",
            actual=hit))
    return inv, findings, engine
