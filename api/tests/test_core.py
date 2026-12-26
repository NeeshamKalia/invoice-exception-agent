from decimal import Decimal as D

import pytest

from app.config import ROOT
from app.extraction import Unreadable, grounding, number, pdf_text, to_invoice
from app.gst import valid_gstin
from app.matching import match, pair_line, rupees
from app.models import Invoice, Line, PastInvoice, POLine, PurchaseOrder
from app.safety import mask, suspicious
from evals.run import refs_for, wilson_upper


def check(inv, refs, data, **kw):
    return {f.code for f in match(inv, refs, buyer_gstin=data["buyer"]["gstin"], **kw).findings}


@pytest.fixture
def clean(data):
    inv = Invoice(**data["cases"]["inv-01"]["invoice"])
    return inv, refs_for(inv, data)


def test_gstin_check_digit():
    assert valid_gstin("27AAPFU0939F1ZV")  # widely published example number
    assert not valid_gstin("27AAPFU0939F1ZW")
    assert not valid_gstin("")


def test_clean_invoice_has_no_findings(clean, data):
    assert check(*clean, data) == set()


@pytest.mark.parametrize("pct,flag", [("1.99", False), ("2.00", False), ("2.10", True)])
def test_price_tolerance_edges(clean, data, pct, flag):
    inv, refs = clean
    refs.po.lines[0].unit_price = D("1000")
    ln = inv.lines[0]
    ln.unit_price = D(1000) * (1 + D(pct) / 100)
    ln.amount = (ln.qty * ln.unit_price).quantize(D("0.01"))
    assert ("PRICE_VARIANCE" in check(inv, refs, data)) is flag


def test_quantity_already_billed_counts(clean, data):
    inv, refs = clean
    refs.po.lines[0].billed = D(1)
    assert "QTY_OVER_RECEIVED" in check(inv, refs, data)


def test_same_item_split_over_two_lines_is_summed(clean, data):
    inv, refs = clean
    inv.lines = [inv.lines[0], inv.lines[0].model_copy()]
    assert "QTY_OVER_RECEIVED" in check(inv, refs, data)


@pytest.mark.parametrize("other", ["06-26-27-401", "06/26-27/401", "06 26 27 401"])
def test_duplicate_ignores_separators(clean, data, other):
    inv, refs = clean
    refs.history = [PastInvoice(invoice_number=other, total=D(1))]
    assert "DUPLICATE" in check(inv, refs, data)


def test_duplicate_with_new_number(clean, data):
    inv, refs = clean
    refs.history = [PastInvoice(invoice_number="X9", total=inv.total, invoice_date=inv.invoice_date)]
    assert "DUPLICATE" in check(inv, refs, data)


def test_high_value_always_needs_a_person(clean, data):
    assert check(*clean, data, auto_clear_limit=D(10)) == {"HIGH_VALUE"}


def test_another_suppliers_order(clean, data):
    inv, refs = clean
    refs.po.vendor_id = "V01"
    assert "PO_VENDOR" in check(inv, refs, data)


def test_ambiguous_description_is_left_to_a_person():
    lines = [POLine(sku=s, description=f"Hex bolt M12 x {n} zinc", hsn="7318", qty=1, unit_price=1, gst_rate=18)
             for s, n in (("A", 50), ("B", 60))]
    ln = Line(description="Hex bolt M12 zinc", hsn="7318", qty=1, unit_price=1, gst_rate=18, amount=1)
    assert pair_line(ln, PurchaseOrder(number="P", vendor_id="V", lines=lines), set()) is None


def test_values_not_on_the_document_are_flagged(clean):
    inv, _ = clean
    text = pdf_text((ROOT / "data/invoices/inv-01.pdf").read_bytes(), 20)
    assert grounding(inv, text) == []
    inv.lines[0].qty += 1
    inv.total += 1
    titles = {f.title for f in grounding(inv, text)}
    assert titles == {"Could not confirm the total", "Could not confirm the line 1 quantity"}


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "1e99", "abc", ""])
def test_bad_numbers_are_refused(bad):
    with pytest.raises(Unreadable):
        number(bad)


def test_missing_total_is_unreadable():
    from app.extraction import Draft

    with pytest.raises(Unreadable):
        to_invoice(Draft(**{**dict.fromkeys(Draft.model_fields), "invoice_number": "1", "lines": []}))


def test_masking():
    text = mask("GSTIN 07AATCY6027L1ZJ acct 50104976093706 HDFC0001206 a.b@c.in 9876543210 total 86602.56")
    assert text == "GSTIN [GSTIN] acct [ACCOUNT] [IFSC] [EMAIL] [PHONE] total 86602.56"


def test_injection_tripwire(data):
    for c in data["cases"].values():
        if c["note"]:
            assert suspicious(c["note"])
    assert not suspicious("Goods once sold will not be taken back.\nSubject to Ludhiana jurisdiction.")


def test_rupee_grouping():
    assert [rupees(D(x)) for x in ("5", "1234.5", "1234567.5")] == ["₹5.00", "₹1,234.50", "₹12,34,567.50"]


def test_zero_errors_is_not_zero_risk():
    assert 0.1 < wilson_upper(0, 30) < 0.13
