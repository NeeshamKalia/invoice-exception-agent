"""Three-way matching. Pure functions, no model calls: every rupee comparison happens here."""

import re
from decimal import ROUND_HALF_UP, Decimal
from difflib import SequenceMatcher

from .gst import valid_gstin
from .models import Finding, Invoice, Line, LineMatch, LooseLine, MatchResult, PurchaseOrder, Refs

PAISA = Decimal("0.01")
CARRIAGE = re.compile(r"\b(freight|cartage|transport(ation)?|delivery|courier|loading|handling) (charges?|cost|fee)\b|^freight$", re.I)
# 0 may be fraud or a double payment, 1 is wrong money or goods, 2 needs a look. Decides what is shown first.
PRIORITY = {"BANK_CHANGED": 0, "SUSPICIOUS_TEXT": 0, "DUPLICATE": 0, "OWN_RECORDS": 0, "NEW_SUPPLIER": 0} | dict.fromkeys(
    ("NO_TEXT_LAYER", "HIGH_VALUE", "DATE_MISSING", "BANK_MISSING", "EARLIER_UNMATCHED", "HSN_DIFFERS",
     "ITEM_DIFFERS", "UNMATCHED_LINE", "FREIGHT", "NOT_ON_DOCUMENT", "RECORDS_LIMIT", "ON_HOLD", "ONE_LOADER",
     "LATE_ORDER"), 2)
ROUNDING = Decimal("1.00")  # invoices are commonly rounded to the nearest rupee


def priority(code: str) -> int:
    return PRIORITY.get(code, 1)


def q(x: Decimal) -> Decimal:
    return x.quantize(PAISA, ROUND_HALF_UP)


def rupees(x: Decimal) -> str:
    """Indian digit grouping: 1234567.5 -> ₹12,34,567.50"""
    sign = "-" if x < 0 else ""
    whole, frac = f"{abs(q(x)):.2f}".split(".")
    head, tail = whole[:-3], whole[-3:]
    groups = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    return f"{sign}₹{','.join([*groups, tail])}.{frac}"


def num(x: Decimal) -> str:
    return f"{x.normalize():f}"


def norm_number(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", value.upper())


def words(s: str) -> list[str]:
    """Sorted words with numbers split from letters, so "10mm" and "10 mm" are the same."""
    return sorted(re.findall(r"\d+(?:\.\d+)?|[a-z]+", s.lower()))


def sizes(s: str) -> list[str]:
    return [w for w in words(s) if w[0].isdigit()]


def similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, " ".join(words(a)), " ".join(words(b))).ratio()


def pair_line(line: Line, po: PurchaseOrder, used: set[int]) -> int | None:
    if line.sku and norm_number(line.sku):
        for i, p in enumerate(po.lines):
            if norm_number(p.sku) == norm_number(line.sku):
                return i
        return None
    scored = sorted(
        (
            (similarity(line.description, p.description), i)
            for i, p in enumerate(po.lines)
            if i not in used and sizes(line.description) == sizes(p.description)
        ),
        reverse=True,
    )
    if not scored or scored[0][0] < 0.75:
        return None
    if len(scored) > 1 and scored[0][0] - scored[1][0] < 0.08:
        return None  # two PO lines look equally likely: a person decides
    return scored[0][1]


def looks_like(old: LooseLine, line: Line) -> bool:
    if old.sku and line.sku and norm_number(old.sku) == norm_number(line.sku):
        return True
    return (old.qty, old.price) == (line.qty, line.unit_price) or (
        sizes(old.description) == sizes(line.description) and similarity(old.description, line.description) >= 0.6)


def match(
    inv: Invoice,
    refs: Refs,
    *,
    buyer_gstin: str,
    tolerance_pct: Decimal = Decimal(2),
    auto_clear_limit: Decimal = Decimal(500000),
) -> MatchResult:
    out: list[Finding] = []
    rows: list[LineMatch] = []

    def add(code, severity, title, detail, **kw):
        out.append(Finding(code=code, severity=severity, title=title, detail=detail, **kw))

    # Who sent it
    if not inv.vendor_gstin or not valid_gstin(inv.vendor_gstin):
        add("GSTIN_INVALID", "block", "Supplier GSTIN is not valid",
            "The GSTIN is missing or fails its format or check digit.", actual=inv.vendor_gstin)
    elif refs.vendor is None:
        add("UNKNOWN_VENDOR", "block", "Supplier is not on record",
            "No supplier in the vendor list has this GSTIN.", actual=inv.vendor_gstin)
    if inv.buyer_gstin != buyer_gstin:
        add("BUYER_GSTIN", "block", "Invoice is not addressed to us",
            "The buyer GSTIN is missing or is not our registration.",
            expected=buyer_gstin, actual=inv.buyer_gstin)

    if inv.invoice_date is None:
        add("DATE_MISSING", "review", "Invoice date is missing or unclear",
            "Without a date we cannot fully check for repeats. Read it from the document.")
    vendor = refs.vendor or refs.po_vendor
    if vendor and not vendor.confirmed:
        add("NEW_SUPPLIER", "block", "Supplier is waiting for a second person",
            f"{vendor.name} was added from a file and nobody else has confirmed it yet.")
    if vendor:
        accounts = {x for x in [inv.bank_account, *inv.printed_accounts] if x} - {vendor.bank_account}
        codes = {x for x in [inv.ifsc, *inv.printed_ifsc] if x} - {vendor.ifsc}
        if accounts or codes:
            shown = f"account ending {min(accounts)[-4:]}" if accounts else f"IFSC {min(codes)}"
            add("BANK_CHANGED", "block", "Bank details differ from our records",
                "Call the supplier on a known number before changing any payment details.",
                expected=f"account ending {vendor.bank_account[-4:]}" if accounts else f"IFSC {vendor.ifsc}",
                actual=shown, amount=inv.total)
        if not inv.bank_account or not inv.ifsc:
            add("BANK_MISSING", "review", "Bank details could not be read in full",
                "The account number or IFSC was not found, so it could not be compared with our records.")

    # Have we seen it before
    mine = norm_number(inv.invoice_number)
    for past in refs.history:
        if norm_number(past.invoice_number) == mine:
            add("DUPLICATE", "block", "Invoice number already received",
                f"{past.invoice_number} from this supplier is already recorded ({past.status}).",
                expected="new invoice number", actual=inv.invoice_number, amount=inv.total)
            break
        if past.total == inv.total and (
            past.invoice_date is None or inv.invoice_date is None or past.invoice_date == inv.invoice_date
        ):
            add("DUPLICATE", "block", "Looks like an invoice already received",
                f"{past.invoice_number} has the same supplier and total ({past.status}), and no different date.",
                actual=inv.invoice_number, amount=inv.total)
            break

    # Lines against the order and the receipts
    po = refs.po
    if po is None:
        add("NO_PO", "block", "Purchase order not found",
            "The invoice has no purchase order number that exists in our records.",
            actual=inv.po_number)
    elif refs.vendor and po.vendor_id != refs.vendor.id:
        add("PO_VENDOR", "block", "Purchase order belongs to another supplier",
            f"{po.number} was not issued to this supplier.",
            expected=refs.po_vendor.name if refs.po_vendor else None, actual=refs.vendor.name)

    if refs.own_records:
        add("OWN_RECORDS", "review", "The same person loaded the order and the invoice",
            "Whoever loads an order or receipt cannot have their own invoice cleared against it without a second person.")
    if refs.loader_limit is not None and inv.total > refs.loader_limit:
        add("RECORDS_LIMIT", "review", "The order was loaded by someone with a lower limit",
            "Whoever loaded the order or receipt cannot approve this much, so another person has to look.",
            expected=f"up to {rupees(refs.loader_limit)}", actual=rupees(inv.total))
    if po and po.unplaced:
        add("EARLIER_UNMATCHED", "review", "An earlier invoice on this order has an unmatched item",
            f"Check that {', '.join(po.unplaced[:3])} did not already bill these goods under another name.")
    elif po and (earlier := sorted({x.invoice_number or "an invoice with no number" for x in refs.loose
                                    if any(looks_like(x, line) for line in inv.lines)})):
        add("EARLIER_UNMATCHED", "review", "Similar goods were paid for without an order",
            f"Check that {', '.join(earlier[:3])} did not already bill these goods.")
    if refs.one_loader:
        add("ONE_LOADER", "review", "One person loaded both the order and the receipt",
            "Nobody else has confirmed that these goods were ordered and arrived. Load them as two people to let such invoices clear.")
    if refs.late_order:
        add("LATE_ORDER", "review", "The order was loaded or changed after the invoice arrived",
            "Check that the order was agreed before the invoice, and was not written to fit it.")

    used: set[int] = set()
    claimed: dict[int, Decimal] = {}
    for n, line in enumerate(inv.lines, 1):
        i = pair_line(line, po, used) if po else None
        p = po.lines[i] if po and i is not None else None
        rows.append(LineMatch(
            line=n, description=line.description, sku=p.sku if p else line.sku,
            ordered=p.qty if p else None, received=p.received if p else None,
            billed_before=p.billed if p else None, invoiced=line.qty,
            po_price=p.unit_price if p else None, invoice_price=line.unit_price,
        ))
        if line.qty <= 0 or line.unit_price < 0:
            add("BAD_LINE", "block", f"Line {n} has a zero or negative value",
                "Credit lines need a credit note.", line=n, actual=num(line.qty))
        if abs(q(line.qty * line.unit_price) - line.amount) > PAISA:
            add("TOTAL_MATH", "block", f"Line {n} amount does not add up",
                "Quantity times rate is not the amount shown.", line=n,
                expected=rupees(line.qty * line.unit_price), actual=rupees(line.amount),
                amount=abs(line.amount - q(line.qty * line.unit_price)))
        if not po:
            continue
        if p is None and CARRIAGE.search(line.description.strip()):
            add("FREIGHT", "block", f"Line {n} charges for freight", "Freight is not on the order. Whether it can be billed depends on "
                "the supplier's agreement.", line=n, actual=rupees(line.amount), amount=line.amount)
            continue
        if p is None:
            add("UNMATCHED_LINE", "block", f"Line {n} is not on the purchase order",
                f"Nothing on {po.number} clearly matches “{line.description}”.", line=n,
                amount=line.amount)
            continue
        used.add(i)
        if line.hsn != p.hsn:
            add("HSN_DIFFERS", "block", f"Line {n} has a different HSN code",
                "The code decides the tax rate and may mean different goods.", line=n,
                expected=p.hsn, actual=line.hsn)
        same = words(line.description) == words(p.description)
        by_code = line.sku and sizes(line.description) == sizes(p.description) \
            and similarity(line.description, p.description) >= 0.6
        if not same and not by_code:
            add("ITEM_DIFFERS", "block", f"Line {n} is described differently from the order",
                "It may be the same item or a different size or type.", line=n,
                expected=p.description, actual=line.description, amount=line.amount)
        over = line.unit_price - p.unit_price
        if over > p.unit_price * tolerance_pct / 100:
            pct = (over / p.unit_price * 100).quantize(Decimal("0.1")) if p.unit_price else None
            add("PRICE_VARIANCE", "block", f"Line {n} costs more than agreed",
                f"The rate is {pct}% above the order. The allowed difference is "
                f"{num(tolerance_pct)}%.", line=n, expected=rupees(p.unit_price),
                actual=rupees(line.unit_price), amount=q(over * line.qty))
        claimed[i] = claimed.get(i, Decimal(0)) + line.qty
        available = max(p.received - p.billed, Decimal(0))
        if claimed[i] > available:
            excess = min(claimed[i] - available, line.qty)
            add("QTY_OVER_RECEIVED", "block", f"Line {n} bills for more than we received",
                f"Received {num(p.received)}, already billed {num(p.billed)}, "
                f"this invoice bills {num(claimed[i])}.", line=n,
                expected=num(available), actual=num(claimed[i]), amount=q(excess * line.unit_price))
        if p.received > p.qty and claimed[i] <= available and p.billed + claimed[i] > p.qty:
            add("OVER_ORDERED", "block", f"Line {n} bills for more than we ordered",
                f"Receipts show {num(p.received)}, but only {num(p.qty)} were ordered. A receipt may be recorded twice.",
                line=n, expected=num(p.qty), actual=num(p.billed + claimed[i]),
                amount=q((p.billed + claimed[i] - p.qty) * line.unit_price))
        if line.gst_rate != p.gst_rate:
            add("GST_RATE", "block", f"Line {n} uses a different GST rate",
                "The rate is not the one on the purchase order.", line=n,
                expected=f"{num(p.gst_rate)}%", actual=f"{num(line.gst_rate)}%",
                amount=q(abs(line.gst_rate - p.gst_rate) * line.amount / 100))

    # Totals and tax
    taxable = sum((x.amount for x in inv.lines), Decimal(0))
    if abs(taxable - inv.taxable) > ROUNDING:
        add("TOTAL_MATH", "block", "Lines do not add up to the taxable value",
            "The sum of the lines differs from the taxable value shown.",
            expected=rupees(taxable), actual=rupees(inv.taxable), amount=abs(taxable - inv.taxable))
    tax = q(sum((x.amount * x.gst_rate / 100 for x in inv.lines), Decimal(0)))
    charged = inv.cgst + inv.sgst + inv.igst
    if abs(tax - charged) > ROUNDING:
        add("GST_MATH", "block", "GST amount is wrong",
            "Tax worked out from the lines differs from the tax charged.",
            expected=rupees(tax), actual=rupees(charged), amount=abs(tax - charged))
    if inv.vendor_gstin and valid_gstin(inv.vendor_gstin) and charged:
        intra = inv.vendor_gstin[:2] == buyer_gstin[:2]
        wrong = inv.igst > 0 if intra else (inv.cgst > 0 or inv.sgst > 0)
        if wrong or (intra and abs(inv.cgst - inv.sgst) > PAISA):
            add("GST_TYPE", "block", "Wrong type of GST charged",
                "Supplies within the state carry CGST and SGST in equal parts; supplies from "
                "another state carry IGST.", expected="CGST + SGST" if intra else "IGST",
                actual="IGST" if inv.igst > 0 else "CGST + SGST", amount=charged)
    if abs(inv.taxable + charged - inv.total) > ROUNDING:
        add("TOTAL_MATH", "block", "Invoice total does not add up",
            "Taxable value plus GST is not the total shown.",
            expected=rupees(inv.taxable + charged), actual=rupees(inv.total),
            amount=abs(inv.taxable + charged - inv.total))
    if not inv.lines:
        add("UNREADABLE", "block", "No line items found", "Read the document and enter it by hand.")
    if inv.total > auto_clear_limit:
        add("HIGH_VALUE", "review", "Above the limit for automatic clearing",
            "Invoices over this amount always need a person.",
            expected=f"up to {rupees(auto_clear_limit)}", actual=rupees(inv.total))
    if refs.held:
        add("ON_HOLD", "review", "On hold", "A person put this invoice on hold, so it cannot clear by itself.")
    return MatchResult(findings=out, lines=rows)
