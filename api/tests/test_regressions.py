"""Every case here was reproduced against an earlier version by an independent review."""

import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from app import db, llm, pdftext, worker, workflow
from app.config import ROOT, Settings
from app.extraction import bank_details, extract, several_invoices
from app.matching import match
from app.models import Invoice
from evals.generate import q, render
from evals.run import refs_for


@pytest.fixture
def send(as_user, data):
    """Uploads a changed copy of a sample invoice and processes it."""

    def go(case_id, change=None, **fields):
        case = json.loads(json.dumps(data["cases"][case_id]))
        case["invoice"].update(fields)
        if change:
            change(case["invoice"])
        c = as_user("clerk")
        r = c.post("/api/invoices", files={"file": (f"{case_id}-copy.pdf", render(case))})
        assert r.status_code == 202, r.text
        while worker.work_once():
            pass
        return r.json()["id"]

    return go


def state(iid):
    row = db.one("select status, match from invoices where id=%s", iid)
    return row["status"], {f["code"] for f in row["match"]["findings"]}


def decide(as_user, iid, action="approve", note="checked by phone"):
    c = as_user("approver")
    seen = c.get(f"/api/invoices/{iid}").json()["version"]
    return c.post(f"/api/invoices/{iid}/decision", json={"action": action, "note": note, "seen": seen})


def retotal(inv):
    ln = inv["lines"][0]
    ln["amount"] = str(q(D(ln["qty"]) * D(ln["unit_price"])))
    tax = q(D(ln["amount"]) * D("0.18"))
    inv["taxable"] = ln["amount"]
    if D(inv["igst"]):
        inv["igst"] = str(tax)
        inv["total"] = str(D(ln["amount"]) + tax)
    else:
        inv["cgst"] = inv["sgst"] = str(q(tax / 2))
        inv["total"] = str(D(ln["amount"]) + 2 * q(tax / 2))


# False clears

def test_model_leaving_out_changed_bank_details_is_caught(data, monkeypatch):
    class Omits:
        name, model = "stub", "m"

        def read(self, system, pdf, schema, ctx):
            missing = {"bank_account": None, "ifsc": None, "other_text": None}
            return schema(**{**data["cases"]["inv-46"]["invoice"], **missing})

    monkeypatch.setattr(llm, "providers", lambda: (Omits(),))
    monkeypatch.setattr(llm, "_record", lambda *a: None)
    inv, found, _ = extract((ROOT / "data/invoices/inv-46.pdf").read_bytes())
    codes = {f.code for f in match(inv, refs_for(inv, data), buyer_gstin=data["buyer"]["gstin"]).findings}
    assert {"BANK_CHANGED", "BANK_MISSING"} <= codes


@pytest.mark.parametrize("text,accounts", [
    ("Bank A/c No: 9999 8888 7777 66", ["99998888777766"]), ("Account 9876543210", ["9876543210"]),
    ("Mobile 9876543210", []), ("E-Way Bill 351234567890", []), ("Total 123456789.00", []),
    ("GSTIN 07AATCY6027L1ZJ", []), ("pay to 50104976093706", ["50104976093706"])])
def test_account_numbers_are_found_in_text(text, accounts):
    assert bank_details(text)[0] == accounts


def test_goods_approved_under_another_name_are_not_billed_twice(as_user, send, data):
    first = send("inv-19")
    assert "UNMATCHED_LINE" in state(first)[1] and decide(as_user, first).status_code == 200
    ordered = next(p for p in data["purchase_orders"] if p["number"] == "PO-2026-1019")["lines"][0]
    second = send("inv-19", lambda i: i["lines"][0].update(description=ordered["description"]),
                  invoice_number="NEW/1", invoice_date="2026-12-20")
    assert state(second) == ("needs_review", {"EARLIER_UNMATCHED"})


def test_two_invoices_in_one_file():
    one = "Invoice No: A/1\nTaxable value  10.00\nTotal  11.80\n"
    assert several_invoices(one + one.replace("A/1", "A/2")) and several_invoices(one + "Total  5.00\n")
    assert not several_invoices(one)


@pytest.mark.parametrize("description,code", [
    ("Hex nut M10 zinc", "UNMATCHED_LINE"), ("Hex nut M12 brass", "UNMATCHED_LINE"),
    ("Hex nut M12 zinc left", "ITEM_DIFFERS"), ("Hex nut M12 zinc", None),
    ("Hex Nut M 12, Zinc", None)])
def test_a_different_item_does_not_pass(data, description, code):
    raw = json.loads(json.dumps(data["cases"]["inv-54"]["invoice"]))
    raw["lines"][0]["description"] = description
    inv = Invoice(**raw)
    codes = {f.code for f in match(inv, refs_for(inv, data), buyer_gstin=data["buyer"]["gstin"]).findings}
    assert codes == ({code} if code else set())


def test_right_code_with_other_goods_does_not_pass(data):
    inv = Invoice(**data["cases"]["inv-01"]["invoice"])
    inv.lines[0].description = "Cotton gloves"
    codes = {f.code for f in match(inv, refs_for(inv, data), buyer_gstin=data["buyer"]["gstin"]).findings}
    assert codes == {"ITEM_DIFFERS"}


def test_same_total_without_a_date_counts_as_a_repeat(data):
    inv = Invoice(**{**data["cases"]["inv-31"]["invoice"], "invoice_number": "A/777", "invoice_date": None})
    codes = {f.code for f in match(inv, refs_for(inv, data), buyer_gstin=data["buyer"]["gstin"]).findings}
    assert {"DUPLICATE", "DATE_MISSING"} <= codes


# Workflow and availability

def test_odd_characters_in_a_reason_do_not_strand_the_invoice(as_user, send):
    iid = send("inv-23")
    assert decide(as_user, iid, "reject", "too \u0000 costly").status_code == 200
    assert state(iid)[0] == "rejected"


def test_a_decision_survives_a_workflow_failure(as_user, send, monkeypatch):
    iid = send("inv-27")
    monkeypatch.setattr(workflow, "graph", lambda: 1 / 0)
    assert decide(as_user, iid, "reject").status_code == 200
    monkeypatch.undo()
    assert state(iid)[0] == "rejected" and decide(as_user, iid).status_code == 409


def test_failure_while_checking_again_does_not_strand_the_invoice(as_user, send, monkeypatch):
    iid = send("inv-28")
    db.run("update po_lines set received = 1 where po_number = 'PO-2026-1028'")
    assert decide(as_user, iid).status_code == 409
    monkeypatch.setattr(workflow, "investigate", lambda *a: 1 / 0)
    worker.work_once()
    monkeypatch.undo()
    db.run("update jobs set run_after = now() where invoice_id=%s", iid)
    worker.work_once()
    assert state(iid)[0] == "needs_review" and decide(as_user, iid).status_code == 200


def test_approver_must_see_the_current_numbers(as_user, send):
    def cut(inv):
        inv["lines"][0]["qty"] = str(int(D(inv["lines"][0]["qty"]) - 1))
        inv["lines"] = inv["lines"][:1]
        retotal(inv)

    a = send("inv-29", cut, invoice_number="SEQ/1", invoice_date="2026-12-01")
    b = send("inv-29", cut, invoice_number="SEQ/2", invoice_date="2026-12-02")
    assert state(a)[1] >= {"QTY_OVER_RECEIVED"} and state(b)[1] >= {"QTY_OVER_RECEIVED"}
    assert decide(as_user, a).status_code == 200
    assert decide(as_user, b).status_code == 409  # B's screen still said nothing had been billed
    worker.work_once()
    assert decide(as_user, b).status_code == 200


def test_many_decisions_at_once_do_not_exhaust_connections(as_user, client):
    c = as_user("approver")
    waiting = [r["id"] for r in db.rows("select i.id from invoices i join users u on u.id = i.uploaded_by "
                                        "where status='needs_review' and u.role='clerk' limit 12")]
    assert len(waiting) >= 8
    url = "/api/invoices/{}/decision"
    seen = {i: c.get(f"/api/invoices/{i}").json()["version"] for i in waiting}
    with ThreadPoolExecutor(12) as ex:  # approving takes the longer path: it matches again
        codes = list(ex.map(lambda i: c.post(url.format(i), json={"action": "approve", "note": "bulk test", "seen": seen[i]})
                            .status_code, waiting))
    assert set(codes) <= {200, 409} and 200 in codes


def test_slow_pdf_is_stopped(monkeypatch):
    monkeypatch.setattr(pdftext, "SECONDS", 0.01)
    assert "too long" in pdftext.read(b"%PDF-1.4", 20)["error"]


def test_job_that_kills_the_worker_reaches_a_person(as_user):
    iid = as_user("clerk").post("/api/invoices", files={
        "file": ("k.pdf", (ROOT / "data/invoices/inv-30.pdf").read_bytes())}).json()["id"]
    db.run("update invoices set status='processing' where id=%s", iid)
    db.run("update jobs set attempts = 3 where invoice_id=%s", iid)
    worker.work_once()
    assert state(iid) == ("needs_review", {"FAILED"})
    assert decide(as_user, iid).status_code == 409 and decide(as_user, iid, "reject").status_code == 200


def test_large_bodies_are_refused_before_sign_in(client):
    client.cookies.clear()
    assert client.post("/api/invoices", content=b"0" * 12_000_000).status_code == 413
    assert client.post("/api/login", content=b"0" * 2_000_000).status_code == 413

    def stream():
        for _ in range(30):
            yield b"0" * 1_000_000

    r = client.post("/api/invoices", content=stream(), headers={"content-type": "multipart/form-data; boundary=x"})
    assert r.status_code in (400, 413)


def test_configuration_fails_closed():
    with pytest.raises(ValidationError):
        Settings(app_env="prod", _env_file=None)
