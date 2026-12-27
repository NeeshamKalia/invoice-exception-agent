"""Ways around the controls that an independent review reproduced, or that turned up while fixing them."""

import io
import json
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor

import pytest
from openpyxl import Workbook

from app import db, pdfimage, sheetread, worker, workflow
from app.config import ROOT
from app.spreadsheets import BadFile, number, read_table
from evals.generate import render
from tests.test_product import GSTIN, agree, bank, drain, load, orders  # noqa: F401 - bank is a fixture
from tests.test_regressions import decide, send, state  # noqa: F401 - send is a fixture

GRN = "GRN No,PO No,Item Code,Qty\n"


def lines(number_, inv, rate=None):
    head = "PO No,Party GSTIN,Item Code,Description,HSN Code,Qty,Rate,GST %\n"
    return head + "".join(f"{number_},{inv['vendor_gstin']},{x['sku']},{x['description']},{x['hsn']},{x['qty']},"
                          f"{rate or x['unit_price']},{x['gst_rate']}\n" for x in inv["lines"])


def received(number_, inv, grn):
    return GRN + "".join(f"{grn},{number_},{x['sku']},{x['qty']}\n" for x in inv["lines"])


@pytest.fixture
def inv(data):
    return data["cases"]["inv-05"]["invoice"]


def see(c, iid):
    return c.get(f"/api/invoices/{iid}").json()


# One person acting alone

def test_loading_records_does_not_get_around_an_approval_limit(as_user, send, inv):  # noqa: F811
    db.run("update users set approval_limit=100 where email='junior@example.com'")
    iid = send("inv-05", po_number="PO-C1", invoice_number="C/1", invoice_date="2026-10-01")
    c = as_user("junior")
    load(c, "orders", lines("PO-C1", inv))
    load(c, "receipts", received("PO-C1", inv, "C-1"))
    drain()
    assert state(iid) == ("needs_review", {"RECORDS_LIMIT", "ONE_LOADER", "LATE_ORDER"})
    db.run("update users set approval_limit=null where email='junior@example.com'")
    d = see(as_user("junior"), iid)
    assert not d["can_approve"] and "You loaded" in d["blocked"] and "Meher" not in d["approvers"]
    body = {"action": "approve", "note": "mine, all fine", "seen": d["version"]}
    assert as_user("junior").post(f"/api/invoices/{iid}/decision", json=body).status_code == 409
    db.run("update users set approval_limit=100000 where email='junior@example.com'")


def test_one_administrator_cannot_create_or_become_an_approver(as_user):
    c = as_user("admin")
    r = c.post("/api/users", json={"email": "fake@example.com", "name": "Fake", "role": "approver", "approval_limit": None}).json()
    assert r["password"] is None and r["waiting"]
    assert not db.one("select active from users where id=%s", r["id"])["active"]
    assert agree(c).status_code == 409
    clerk = db.one("select id from users where email='clerk@example.com'")["id"]
    for body in ({"role": "approver"}, {"role": "admin"}):
        assert c.post(f"/api/users/{clerk}", json={**body, "active": True, "approval_limit": None}).json()["waiting"]
        assert db.one("select role from users where id=%s", clerk)["role"] == "clerk"
        assert agree(as_user("approver"), approve=False).status_code == 200
        c = as_user("admin")
    boss = db.one("select id, password_hash from users where email='approver@example.com'")
    assert c.post(f"/api/users/{boss['id']}/reset").json()["password"] is None
    assert db.one("select password_hash from users where id=%s", boss["id"])["password_hash"] == boss["password_hash"]
    assert agree(as_user("approver")).status_code == 409  # nor may the person it is about
    assert agree(as_user("junior"), approve=False).status_code == 200
    c = as_user("junior")
    second = agree(c).json()["half"]
    password = f"{r['half']}.{second}"
    c.cookies.clear()
    for part in (second, r["half"], f"{second}.{r['half']}", f"{second}.{second}"):  # neither of the two can sign in
        assert c.post("/api/login", json={"email": "fake@example.com", "password": part}).status_code == 401
    assert c.post("/api/login", json={"email": "fake@example.com", "password": password}).status_code == 200
    assert as_user("clerk").get("/api/confirmations").status_code == 403


def test_raising_a_limit_waits_and_lowering_it_does_not(as_user):
    c = as_user("admin")
    who = db.one("select id from users where email='junior@example.com'")["id"]
    body = {"role": "approver", "active": True}
    assert c.post(f"/api/users/{who}", json={**body, "approval_limit": 200000}).json()["waiting"]
    assert c.post(f"/api/users/{who}", json={**body, "approval_limit": 50000}).json() == {"waiting": False}
    assert not c.get("/api/confirmations").json()["items"]  # the older request cannot undo it
    assert c.post(f"/api/users/{who}", json=body).status_code == 422  # leaving the limit out is not "no limit"
    assert db.one("select approval_limit from users where id=%s", who)["approval_limit"] == 50000
    db.run("update users set approval_limit=100000 where id=%s", who)


def test_a_supplier_added_by_one_person_cannot_be_paid(as_user, data):
    gstin, c = "27AAPFU0939F1ZV", as_user("admin")
    r = load(c, "suppliers", f"Supplier name,GSTIN,Bank account,IFSC,Phone\nShell Co,{gstin},123456789012,HDFC0001201,0161 555 0199\n")
    assert r.json()["added"] == 1
    case = json.loads(json.dumps(data["cases"]["inv-05"]))
    i = case["invoice"]
    tax = float(i["cgst"]) + float(i["sgst"]) + float(i["igst"])
    i.update(vendor_gstin=gstin, bank_account="123456789012", ifsc="HDFC0001201", po_number="PO-C2",
             invoice_number="S/1", igst=f"{tax:.2f}", cgst="0", sgst="0")
    load(c, "orders", lines("PO-C2", i))
    load(as_user("approver"), "receipts", received("PO-C2", i, "C-2"))
    iid = as_user("clerk").post("/api/invoices", files={"file": ("s.pdf", render(case))}).json()["id"]
    drain()
    assert state(iid) == ("needs_review", {"NEW_SUPPLIER"})
    assert decide(as_user, iid).status_code == 409 and agree(as_user("admin")).status_code == 409
    assert agree(as_user("approver")).status_code == 200
    drain()
    assert state(iid) == ("cleared", set())


# Wrong or repeated records

def test_ordered_quantity_is_not_loaded_as_received(as_user):
    c = as_user("approver")
    load(c, "orders", orders("PO-C3", qty=100))
    load(c, "receipts", "GRN No,PO No,Item Code,Ordered Qty,Received Qty,Accepted Qty\nC-3,PO-C3,AA-1,100,5,4\n")
    assert db.one("select received from po_lines where po_number='PO-C3'")["received"] == 4
    r = load(c, "orders", orders("PO-C4").replace("Rate", "Rate,Price").replace("100.00", "100.00,90"))
    assert r.status_code == 422 and "More than one column" in r.json()["detail"]
    assert load(c, "receipts", "GRN No,PO No,Item Code,Qty,Qty\nC-4,PO-C3,AA-1,1,2\n").status_code == 422


def test_one_receipt_written_three_ways_counts_once(as_user):
    c = as_user("approver")
    load(c, "orders", orders("PO-C5"))
    for name in ("C-77", "C 77", "c/77"):
        load(c, "receipts", f"{GRN}{name},PO-C5,AA-1,10\n")
    assert db.one("select received from po_lines where po_number='PO-C5'")["received"] == 10


def test_billing_more_than_was_ordered_is_a_finding(as_user, send, inv):  # noqa: F811
    load(as_user("admin"), "orders", lines("PO-C6", {**inv, "lines": [{**x, "qty": "1"} for x in inv["lines"]]}))
    load(as_user("approver"), "receipts", received("PO-C6", inv, "C-6"))
    assert state(send("inv-05", po_number="PO-C6", invoice_number="C/6", invoice_date="2026-10-06"))[1] == {"OVER_ORDERED"}


def test_a_receipt_is_loaded_whole_or_not_at_all(as_user):
    c = as_user("approver")
    load(c, "orders", orders("PO-C7") + orders("PO-C7", sku="BB-2").split("\n", 1)[1])
    r = load(c, "receipts", f"{GRN}C-7,PO-C7,AA-1,5\nC-7,PO-C7,BB-2,five\n").json()
    assert r["added"] == 0 and [x["row"] for x in r["rejected"]] == [2, 3]
    assert load(c, "receipts", f"{GRN}C-7,PO-C7,AA-1,5\nC-7,PO-C7,BB-2,5\n").json()["added"] == 2


def test_repeated_order_lines_and_codes_without_letters_are_rejected(as_user):
    c = as_user("approver")
    r = load(c, "orders", orders("PO-C8") + orders("PO-C8", rate="15").split("\n", 1)[1]).json()
    assert r["added"] == 0 and r["rejected_count"] == 2 and "more than once" in r["rejected"][0]["reason"]
    assert load(c, "orders", orders("PO-C8", sku="सरिया")).json()["rejected_count"] == 1


@pytest.mark.parametrize("value", ["12,5", "612,50", "1.234,56", "1,2,3", "12,34"])
def test_commas_that_could_be_decimals_are_not_guessed(value):
    with pytest.raises(ValueError):
        number(value)


@pytest.mark.parametrize("value,want", [("1,234.50", "1234.50"), ("12,34,567", "1234567"), ("1,234,567", "1234567"), ("99,999", "99999")])
def test_both_ways_of_grouping_digits_are_read(value, want):
    assert str(number(value)) == want


def book(change):
    b, out = Workbook(), io.BytesIO()
    change(b.active)
    b.save(out)
    return out.getvalue()


def test_excel_percentages_are_read_as_people_see_them():
    def fill(ws):
        ws.append(["GST %", "Qty"])
        ws.append([0.18, 0.18])
        ws["A2"].number_format = "0%"

    assert read_table(book(fill), 10)[1][:2] == ["18", "0.18"]


def test_workbooks_built_to_exhaust_the_server_are_refused():
    def far(ws):
        ws.append(["a"])
        ws.cell(1_000_000, 1, "b")

    with pytest.raises(BadFile, match="rows below"):
        read_table(book(far), 10)
    small, big = book(lambda ws: ws.append(["a"])), io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(small)) as a, zipfile.ZipFile(big, "w", zipfile.ZIP_DEFLATED) as b:
        for x in a.namelist():
            b.writestr(x, a.read(x) + (b" " * (sheetread.MAX_STYLES + 1) if x.endswith("styles.xml") else b""))
    with pytest.raises(BadFile, match="too large"):
        read_table(big.getvalue(), 10)


# Settling

def test_an_invoice_on_hold_never_clears_by_itself(as_user, send, inv):  # noqa: F811
    load(as_user("admin"), "orders", lines("PO-C9", inv))
    iid = send("inv-05", po_number="PO-C9", invoice_number="C/9", invoice_date="2026-10-09")
    c = as_user("clerk")
    assert c.post(f"/api/invoices/{iid}/hold", json={"on": True, "reason": "goods are defective"}).status_code == 200
    load(as_user("approver"), "receipts", received("PO-C9", inv, "C-9"))
    drain()
    assert state(iid) == ("needs_review", {"ON_HOLD"})
    assert as_user("clerk").post(f"/api/invoices/{iid}/hold", json={"on": False}).status_code == 200
    drain()
    assert state(iid)[0] == "cleared"


def test_goods_are_not_billed_twice_when_the_order_number_is_written_differently(as_user, send, inv):  # noqa: F811
    first = send("inv-05", po_number="po-c10", invoice_number="C/10", invoice_date="2026-10-10")
    assert "NO_PO" in state(first)[1] and decide(as_user, first).status_code == 200
    load(as_user("admin"), "orders", lines("PO-C10", inv))
    load(as_user("approver"), "receipts", received("PO-C10", inv, "C-10"))
    second = send("inv-05", po_number="PO-C10", invoice_number="C/11", invoice_date="2026-10-11")
    assert state(second) == ("needs_review", {"EARLIER_UNMATCHED"})


def test_a_repeat_is_found_when_the_first_came_before_the_supplier_was_known(as_user, send):  # noqa: F811
    first = send("inv-22", invoice_number="C/12", invoice_date="2026-10-12")
    decide(as_user, first)
    db.run("update invoices set vendor_id=null where id=%s", first)
    assert "DUPLICATE" in state(send("inv-22", invoice_number="C-12", invoice_date="2026-10-13"))[1]


def test_approval_applies_only_to_the_result_on_the_screen(as_user, send, inv):  # noqa: F811
    load(as_user("approver"), "orders", lines("PO-C14", inv))
    iid = send("inv-05", po_number="PO-C14", invoice_number="C/14", invoice_date="2026-10-14")
    old = see(as_user("approver"), iid)["version"]
    load(as_user("approver"), "orders", lines("PO-C14", inv, rate="1"))
    drain()
    assert "PRICE_VARIANCE" in state(iid)[1]
    for seen in (old, ""):
        r = as_user("approver").post(f"/api/invoices/{iid}/decision", json={"action": "approve", "note": "short, fine", "seen": seen})
        assert r.status_code == 409 and "changed while" in r.json()["detail"]


def test_retry_after_a_failure_keeps_every_warning(as_user, send, monkeypatch):  # noqa: F811
    monkeypatch.setattr(workflow, "investigate", lambda *a: 1 / 0)
    iid = send("inv-48", invoice_number="C/15", invoice_date="2026-10-15")
    for _ in range(2):
        db.run("update jobs set run_after=now() where invoice_id=%s", iid)
        worker.work_once()
    assert state(iid) == ("needs_review", {"FAILED"})
    monkeypatch.undo()
    assert as_user("clerk").post(f"/api/invoices/{iid}/retry").status_code == 202
    drain()
    assert "SUSPICIOUS_TEXT" in state(iid)[1]


def test_a_bank_change_approved_during_the_check_is_noticed(bank, monkeypatch):  # noqa: F811
    iid, vendor = bank
    new = db.one("select data from invoices where id=%s", iid)["data"]
    with db.pool().connection() as c, c.transaction():
        workflow.recheck(c, "id = %s", iid)
    real = workflow.investigate

    def during(*a):
        db.run("update vendors set bank_account=%s, ifsc=%s where id=%s", new["bank_account"], new["ifsc"], vendor["id"])
        return real(*a)

    monkeypatch.setattr(workflow, "investigate", during)
    drain()
    assert "BANK_CHANGED" not in state(iid)[1]


def test_records_changing_as_a_job_ends_do_not_strand_the_invoice(send, monkeypatch):  # noqa: F811
    iid, real, left = send("inv-24", invoice_number="C/16", invoice_date="2026-10-16"), workflow.process, [1]

    def late(i):
        real(i)
        if left:
            left.pop()
            with db.pool().connection() as c, c.transaction():
                workflow.recheck(c, "id = %s", i)

    with db.pool().connection() as c, c.transaction():
        workflow.recheck(c, "id = %s", iid)
    monkeypatch.setattr(worker, "process", late)
    drain()
    assert state(iid)[0] == "needs_review" and db.one("select done from jobs where invoice_id=%s", iid)["done"]


def test_loading_records_and_holding_invoices_do_not_deadlock(as_user, send, inv):  # noqa: F811
    load(as_user("approver"), "orders", lines("PO-C17", inv))
    iid = send("inv-05", po_number="PO-C17", invoice_number="C/17", invoice_date="2026-10-17")
    c, codes, stop = as_user("approver"), [], threading.Event()

    def hold():
        on = True
        while not stop.is_set():
            codes.append(c.post(f"/api/invoices/{iid}/hold", json={"on": on, "reason": "waiting for goods"}).status_code)
            on = not on

    t = threading.Thread(target=hold)
    t.start()
    try:
        with ThreadPoolExecutor(2) as ex:
            loads = list(ex.map(lambda n: load(c, "orders", lines("PO-C17", inv, rate=str(n + 1))).status_code, range(8)))
    finally:
        stop.set()
        t.join()
    assert set(loads) == {200} and set(codes) <= {200, 409}


# The log and the document

def test_removing_or_blanking_entries_shows(as_user):
    c = as_user("approver")
    c.get("/api/register?start=2026-12-01&end=2026-12-31")
    last = db.one("select * from audit_log order by id desc limit 1")
    db.run("alter table audit_log disable trigger all")
    try:
        db.run("update audit_log set hash=null where id=%s", last["id"])
        with db.pool().connection() as conn:  # what a restart does
            conn.execute(db.SCHEMA.read_text(encoding="utf-8"))
        assert c.get("/api/integrity").json()["broken"] > 0
        db.run("alter table audit_log disable trigger all")
        db.run("delete from audit_log where id=%s", last["id"])
        assert c.get("/api/integrity").json()["broken"] == 1
        db.run("insert into audit_log (id, invoice_id, actor, action, detail, at, hash) values (%s,%s,%s,%s,%s,%s,%s)",
               last["id"], last["invoice_id"], last["actor"], last["action"], json.dumps(last["detail"]), last["at"], last["hash"])
    finally:
        db.run("alter table audit_log enable trigger all")
    assert c.get("/api/integrity").json()["broken"] == 0


def test_the_document_is_drawn_by_the_server(as_user, client):
    c, iid = as_user("clerk"), db.one("select id from invoices where filename='inv-07.pdf'")["id"]
    assert c.get(f"/api/invoices/{iid}/pages").json() == {"pages": 1}
    r = c.get(f"/api/invoices/{iid}/pages/1")
    assert r.headers["content-type"] == "image/jpeg" and r.content.startswith(b"\xff\xd8")
    assert c.get(f"/api/invoices/{iid}/pages/2").status_code == 404
    client.cookies.clear()
    assert client.get(f"/api/invoices/{iid}/pages/1").status_code == 401
    assert pdfimage.draw((ROOT / "data/refs.json").read_bytes(), 0) is None
