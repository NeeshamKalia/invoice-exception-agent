"""What a client asked for before they would buy, and the ways each part could be misused."""

import io
import json
from datetime import UTC, datetime

import pytest
from openpyxl import Workbook, load_workbook

from app import db, records, worker, workflow
from app.spreadsheets import BadFile, number, read_table, workbook
from evals.generate import render
from tests.test_regressions import decide, send, state  # noqa: F401 - send is a fixture

GSTIN = "03AAXFS1204M1Z0"


def load(c, kind, text, save=True, name="f.csv"):
    data = text if isinstance(text, bytes) else text.encode()
    return c.post(f"/api/imports/{kind}?save={str(save).lower()}", files={"file": (name, data)})


def agree(c, approve=True):
    """Answers the newest request that waits for a second person."""
    items = c.get("/api/confirmations").json()["items"]
    return c.post(f"/api/confirmations/{items[-1]['id']}", json={"approve": approve})


def drain():
    while worker.work_once():
        pass


# Loading records

def orders(number, qty=10, rate="100.00", sku="AA-1"):
    return ("PO No,Party GSTIN,Item Code,Description,HSN Code,Qty,Rate,GST %\n"
            f"{number},{GSTIN},{sku},Steel plate 5 mm,7208,{qty},{rate},18\n")


def test_orders_and_receipts_load_with_erp_headings_and_only_once(as_user):
    c = as_user("approver")
    assert load(c, "orders", orders("PO-9001"), save=False).json()["added"] == 1
    assert not db.one("select 1 from po_lines where po_number='PO-9001'")  # a preview keeps nothing
    assert load(c, "orders", orders("PO-9001")).json()["added"] == 1
    grn = "GRN No,PO No,Item Code,Qty\nG-1,PO-9001,aa1,4\nG-1,PO-9001,AA-1,2\nG-2,PO-9001,ZZ,1\n"
    r = load(c, "receipts", grn).json()
    assert r["added"] == 1 and r["rejected"] == [{"row": 4, "reason": "ZZ is not on order PO-9001"}]
    again = load(c, "receipts", grn).json()
    assert again["added"] == 0 and again["same"] == 1
    assert db.one("select received from po_lines where po_number='PO-9001'")["received"] == 6
    r = load(c, "receipts", "GRN No,PO No,Item Code,Qty\nG-1,PO-9001,AA-1,9\n").json()
    assert "already recorded" in r["rejected"][0]["reason"]


@pytest.mark.parametrize("bad", ["x", "1e5", "-3", "0", "NaN", ""])
def test_bad_quantities_are_rejected_with_the_row(as_user, bad):
    r = load(as_user("approver"), "orders", orders("PO-9002", qty=bad)).json()
    assert r["added"] == 0 and r["rejected"][0]["row"] == 2


def test_clerks_cannot_load_records_and_approvers_cannot_add_suppliers(as_user):
    assert load(as_user("clerk"), "orders", orders("PO-9003")).status_code == 403
    assert load(as_user("approver"), "suppliers", records.template("suppliers")).status_code == 403


def test_a_file_cannot_change_bank_or_phone_details(as_user):
    c, v = as_user("admin"), db.one("select * from vendors where id='V01'")
    head = "Supplier name,GSTIN,Bank account,IFSC,Phone\n"
    for account, phone in (("999988887777", v["phone"]), (v["bank_account"], "0999 999 9999")):
        r = load(c, "suppliers", f"{head}{v['name']},{GSTIN},{account},{v['ifsc']},{phone}\n").json()
        assert r["added"] == r["changed"] == 0 and "A file cannot change" in r["rejected"][0]["reason"]
    assert db.one("select * from vendors where id='V01'") == v


def test_long_account_numbers_damaged_by_excel_are_refused(as_user):
    book = Workbook()
    book.active.append(["Supplier name", "GSTIN", "Bank account", "IFSC", "Phone"])
    book.active.append(["New Co", "27AAPFU0939F1ZV", 1234567890123456, "HDFC0001201", "0161 555 0199"])
    out = io.BytesIO()
    book.save(out)
    r = load(as_user("admin"), "suppliers", out.getvalue(), name="s.xlsx").json()
    assert "format the column as text" in r["rejected"][0]["reason"]


@pytest.mark.parametrize("data", [b"", b"a,b\n", b"PK\x03\x04junk", b"\xd0\xcf\x11\xe0old", b"\x00\x01\x02,\n1"])
def test_unusable_files_are_refused_with_a_message(data):
    with pytest.raises(BadFile):
        read_table(data, 100)


def test_loading_the_missing_order_lets_the_invoice_through(as_user, send, data):  # noqa: F811
    case = data["cases"]["inv-01"]["invoice"]
    iid = send("inv-01", po_number="PO-9100", invoice_number="LATE/1", invoice_date="2026-12-21")
    assert "NO_PO" in state(iid)[1]
    c = as_user("approver")
    load(c, "orders", "PO No,Party GSTIN,Item Code,Description,HSN Code,Qty,Rate,GST %\n" + "".join(
        f"PO-9100,{case['vendor_gstin']},{x['sku']},{x['description']},{x['hsn']},{x['qty']},{x['unit_price']},{x['gst_rate']}\n"
        for x in case["lines"]))
    r = load(c, "receipts", "GRN No,PO No,Item Code,Qty\n" + "".join(
        f"G-9100,PO-9100,{x['sku']},{x['qty']}\n" for x in case["lines"])).json()
    assert r["added"] == len(case["lines"])
    drain()
    # The same supplier and total as an earlier sample may still count as a repeat; the order problem is gone.
    assert not state(iid)[1] & {"NO_PO", "QTY_OVER_RECEIVED", "UNMATCHED_LINE"}


def test_nobody_clears_an_invoice_against_records_they_loaded(as_user, data):
    c = as_user("approver")
    case = json.loads(json.dumps(data["cases"]["inv-05"]))
    inv = case["invoice"]
    inv.update(po_number="PO-9200", invoice_number="SELF/1", invoice_date="2026-12-22")
    load(c, "orders", "PO No,Party GSTIN,Item Code,Description,HSN Code,Qty,Rate,GST %\n" + "".join(
        f"PO-9200,{inv['vendor_gstin']},{x['sku']},{x['description']},{x['hsn']},{x['qty']},{x['unit_price']},{x['gst_rate']}\n"
        for x in inv["lines"]))
    load(c, "receipts", "GRN No,PO No,Item Code,Qty\n" + "".join(
        f"G-9200,PO-9200,{x['sku']},{x['qty']}\n" for x in inv["lines"]))
    iid = c.post("/api/invoices", files={"file": ("self.pdf", render(case))}).json()["id"]
    drain()
    assert state(iid)[0] == "needs_review" and "OWN_RECORDS" in state(iid)[1]


# Bank changes

@pytest.fixture
def bank(as_user, send):  # noqa: F811
    """A waiting invoice with changed bank details, and a check started on it."""
    db.run("delete from bank_changes")
    n = db.one("select count(*) as n from invoices")["n"]
    iid = send("inv-46", invoice_number=f"BANK/{n}", invoice_date=f"2026-12-{n % 27 + 1:02d}")
    assert "BANK_CHANGED" in state(iid)[1]
    vendor = db.one("select v.* from vendors v join invoices i on i.vendor_id=v.id where i.id=%s", iid)
    yield iid, vendor
    db.run("update vendors set bank_account=%s, ifsc=%s, phone=%s, phone_changed_at=null where id=%s",
           vendor["bank_account"], vendor["ifsc"], vendor["phone"], vendor["id"])


def test_changed_bank_details_lock_approval_until_two_people_agree(as_user, bank):
    iid, vendor = bank
    db.run("update users set approval_limit=null where email='junior@example.com'")
    assert decide(as_user, iid).status_code == 409
    c = as_user("approver")
    change = c.post(f"/api/invoices/{iid}/bank-change").json()["id"]
    assert c.post(f"/api/invoices/{iid}/bank-change").status_code == 409
    assert c.post(f"/api/bank-changes/{change}/decision", json={"approve": True}).status_code == 409  # no call yet
    assert c.post(f"/api/bank-changes/{change}/call", json={"person": "R Sethi", "confirmed": True}).status_code == 200
    r = c.post(f"/api/bank-changes/{change}/decision", json={"approve": True})
    assert r.status_code == 409 and "different person" in r.json()["detail"]
    assert decide(as_user, iid).status_code == 409
    assert as_user("clerk").post(f"/api/bank-changes/{change}/decision", json={"approve": True}).status_code == 403
    assert as_user("junior").post(f"/api/bank-changes/{change}/decision", json={"approve": True}).status_code == 200
    drain()
    assert "BANK_CHANGED" not in state(iid)[1]
    assert db.one("select bank_account from vendors where id=%s", vendor["id"])["bank_account"] != vendor["bank_account"]
    row = db.one("select phone, called_by, closed_by from bank_changes where id=%s", change)
    assert row["phone"] == vendor["phone"] and row["called_by"] != row["closed_by"]


def test_a_denied_call_ends_the_check_and_keeps_our_details(as_user, bank):
    iid, vendor = bank
    c = as_user("clerk")
    change = c.post(f"/api/invoices/{iid}/bank-change").json()["id"]
    c.post(f"/api/bank-changes/{change}/call", json={"person": "R Sethi", "confirmed": False, "note": "never changed"})
    assert as_user("approver").post(f"/api/bank-changes/{change}/decision", json={"approve": True}).status_code == 409
    assert db.one("select bank_account from vendors where id=%s", vendor["id"])["bank_account"] == vendor["bank_account"]
    assert decide(as_user, iid).status_code == 409 and decide(as_user, iid, "reject").status_code == 200


def test_swapping_the_phone_number_during_a_check_stops_it(as_user, bank):
    iid, vendor = bank
    change = as_user("clerk").post(f"/api/invoices/{iid}/bank-change").json()["id"]
    path = f"/api/suppliers/{vendor['id']}/phone"
    assert as_user("approver").post(path, json={"phone": "0999 999 9999"}).status_code == 403
    assert as_user("admin").post(path, json={"phone": "0999 999 9999"}).status_code == 200
    assert agree(as_user("admin")).status_code == 409  # not the person who asked
    assert db.one("select phone from vendors where id=%s", vendor["id"])["phone"] == vendor["phone"]
    assert agree(as_user("approver")).status_code == 200
    r = as_user("clerk").post(f"/api/bank-changes/{change}/call", json={"person": "Someone", "confirmed": True})
    assert r.status_code == 409 and "phone number was changed" in r.json()["detail"]


# Limits, people and sessions

def test_approval_limit(as_user, send):  # noqa: F811
    iid = send("inv-21", invoice_number="LIMIT/1", invoice_date="2026-12-23")
    total = db.one("select total from invoices where id=%s", iid)["total"]
    db.run("update users set approval_limit=%s where email='junior@example.com'", total - 1)
    c = as_user("junior")
    d = c.get(f"/api/invoices/{iid}").json()
    assert d["can_decide"] and not d["can_approve"] and "Vikram" in d["approvers"] and "Meher" not in d["approvers"]
    body = {"action": "approve", "note": "looks right", "seen": d["version"]}
    assert c.post(f"/api/invoices/{iid}/decision", json=body).status_code == 409
    db.run("update users set approval_limit=%s where email='junior@example.com'", total)
    assert c.post(f"/api/invoices/{iid}/decision", json=body).status_code == 200


def test_a_new_person_must_choose_a_password_and_losing_access_is_immediate(as_user):
    admin = as_user("admin")
    r = admin.post("/api/users", json={"email": "New@example.com", "name": "New Person", "role": "clerk", "approval_limit": None}).json()
    admin.cookies.clear()
    assert admin.post("/api/login", json={"email": "new@example.com", "password": r["password"]}).status_code == 200
    assert admin.get("/api/invoices").status_code == 403
    new = {"current": r["password"], "new": "a much longer phrase"}
    assert admin.post("/api/password", json={**new, "current": "wrong"}).status_code == 401
    old = admin.cookies.get("session")
    assert admin.post("/api/password", json=new).status_code == 200
    assert admin.get("/api/invoices").status_code == 200
    mine = admin.cookies.get("session")
    admin.cookies.set("session", old)
    admin.cookies.clear()
    assert admin.get("/api/invoices", headers={"cookie": f"session={old}"}).status_code == 401
    as_user("admin").post(f"/api/users/{r['id']}", json={"role": "clerk", "active": False, "approval_limit": None})
    admin.cookies.clear()
    assert admin.get("/api/invoices", headers={"cookie": f"session={mine}"}).status_code == 401
    assert admin.post("/api/login", json={"email": "new@example.com", "password": new["new"]}).status_code == 401


def test_admin_pages_are_for_admins_and_nobody_changes_their_own_access(as_user):
    for role in ("clerk", "approver"):
        c = as_user(role)
        assert c.get("/api/users").status_code == 403
        assert c.post("/api/settings", json={"price_tolerance_pct": 9, "auto_clear_limit": 1}).status_code == 403
    c = as_user("admin")
    me = c.get("/api/me").json()["id"]
    assert c.post(f"/api/users/{me}", json={"role": "approver", "active": True, "approval_limit": None}).status_code == 409
    assert c.post("/api/invoices/1/decision", json={"action": "approve", "note": "let me in"}).status_code == 403
    for path in ("/api/imports", "/api/exports", "/api/integrity", "/api/register?start=2026-12-01&end=2026-12-31"):
        assert as_user("clerk").get(path).status_code == 403, path


def test_automatic_clearing_limit_can_be_lowered(as_user, send):  # noqa: F811
    c = as_user("admin")
    c.post("/api/settings", json={"price_tolerance_pct": 2, "auto_clear_limit": 1})
    try:
        iid = send("inv-06", invoice_number="SMALL/1", invoice_date="2026-12-24")
        assert "HIGH_VALUE" in state(iid)[1]
    finally:
        r = as_user("admin").post("/api/settings", json={"price_tolerance_pct": 2, "auto_clear_limit": 500000})
        assert r.json()["waiting"] and db.rules()["auto_clear_limit"] == 1  # looser rules need a second person
        assert agree(as_user("approver")).status_code == 200 and db.rules()["auto_clear_limit"] == 500000


# Daily work

def test_hold_search_and_order(as_user, send):  # noqa: F811
    iid = send("inv-22", invoice_number="HOLD%/1", invoice_date="2026-12-25")
    c = as_user("clerk")
    assert c.post(f"/api/invoices/{iid}/hold", json={"on": True, "reason": " "}).status_code == 422
    assert c.post(f"/api/invoices/{iid}/hold", json={"on": True, "reason": "Waiting for a credit note"}).status_code == 200
    assert iid in [r["id"] for r in c.get("/api/invoices?group=held").json()["items"]]
    assert iid not in [r["id"] for r in c.get("/api/invoices?group=review").json()["items"]]
    assert [r["id"] for r in c.get("/api/invoices", params={"group": "all", "q": "hold%/"}).json()["items"]] == [iid]
    assert c.post(f"/api/invoices/{iid}/hold", json={"on": False}).status_code == 200
    order = [r["priority"] for r in c.get("/api/invoices").json()["items"]]
    assert order == sorted(order) and 0 in order


def test_unread_document_can_be_read_again(as_user):
    iid = db.one("select id from invoices where filename='inv-07.pdf'")["id"]
    c = as_user("clerk")
    assert c.get(f"/api/invoices/{iid}").json()["can_retry"]
    assert c.post(f"/api/invoices/{iid}/retry").status_code == 202
    drain()
    assert state(iid) == ("needs_review", {"UNREADABLE"})
    assert workflow._config(iid)["configurable"]["thread_id"].endswith("-1")


# Reports

def sheets(r):
    assert r.status_code == 200, r.text
    return load_workbook(io.BytesIO(r.content))


def test_each_invoice_is_exported_once(as_user):
    c = as_user("approver")
    first = c.post("/api/exports").json()["id"]
    rows = list(sheets(c.get(f"/api/exports/{first}/file"))["Purchase vouchers"].values)
    assert len(rows) - 1 == db.one("select count(*) as n from invoices where export_id=%s", first)["n"] > 0
    assert c.post("/api/exports").status_code == 409
    assert not db.one("select 1 from invoices where export_id is not null and status not in ('cleared','approved')")


def test_formulas_from_a_supplier_stay_text():
    ws = load_workbook(io.BytesIO(workbook({"S": (["A"], [["=HYPERLINK(\"http://x\")"], ["ok\x00"]])})))["S"]
    assert ws["A2"].data_type == "s" and ws["A3"].value == "ok"


def test_register_lists_overrides_and_shows_tampering(as_user):
    c = as_user("approver")
    today = datetime.now(UTC).date().isoformat()
    book = sheets(c.get(f"/api/register?start={today[:8]}01&end={today}"))
    head, *rows = book["Invoices"].values
    overridden = [dict(zip(head, r, strict=True)) for r in rows if r[7] == "Yes"]
    assert overridden and all(r["Reason"] and r["Decided by"] and r["Problems found"] for r in overridden)
    assert c.get("/api/integrity").json()["broken"] == 0
    row = db.one("select id, detail from audit_log order by id offset 3 limit 1")
    db.run("alter table audit_log disable trigger audit_no_change")
    try:
        db.run("update audit_log set detail='{\"x\": 1}' where id=%s", row["id"])
        assert c.get("/api/integrity").json()["broken"] == 1
        db.run("update audit_log set detail=%s where id=%s", json.dumps(row["detail"]), row["id"])
    finally:
        db.run("alter table audit_log enable trigger audit_no_change")
    assert c.get("/api/integrity").json()["broken"] == 0


def test_gstr2b_shows_whether_credit_can_be_claimed(as_user):
    c = as_user("approver")
    row = db.one("select id, invoice_number, data from invoices where filename='inv-01.pdf'")
    d = row["data"]
    tax = sum(float(d[k]) for k in ("cgst", "sgst", "igst"))
    assert load(c, "gstr2b", f"GSTIN of supplier,Invoice number,Taxable value,Total tax\n"
                             f"{d['vendor_gstin']},{row['invoice_number']},{d['taxable']},{tax:.2f}\n").json()["added"] == 1
    assert c.get(f"/api/invoices/{row['id']}").json()["in_gstr2b"] == "matches"
    other = db.one("select id from invoices where filename='inv-21.pdf'")["id"]
    assert c.get(f"/api/invoices/{other}").json()["in_gstr2b"] == "missing"


def test_overview(as_user):
    d = as_user("clerk").get("/api/overview").json()
    assert d["month"]["checked"] >= d["month"]["cleared"] + d["month"]["rejected"] and d["waiting"]["urgent"] > 0


def test_number_formats():
    assert str(number("₹1,20,892.66")) == "120892.66" and str(number("18%")) == "18"
