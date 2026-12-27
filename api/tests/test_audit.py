"""What the third audit reproduced. Each test fails on the version it looked at."""

import logging

import pytest

from app import db
from app.extraction import bank_details
from app.gst import valid_gstin
from app.investigate import Report, check_report
from app.models import Finding
from app.safety import mask_logs
from tests.test_controls import inv, lines, received, see  # noqa: F401 - inv is a fixture
from tests.test_product import agree, bank, drain, load  # noqa: F401 - bank is a fixture
from tests.test_regressions import decide, send, state  # noqa: F401 - send is a fixture


def gstin(stem):
    return next(stem + x for x in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ" if valid_gstin(stem + x))


def vote(c, iid, **extra):
    return c.post(f"/api/invoices/{iid}/decision",
                  json={"action": "approve", "note": "checked with purchasing", "seen": see(c, iid)["version"], **extra})


def test_demoting_and_promoting_does_not_hand_over_the_account(as_user):
    who = db.one("select id from users where email='junior@example.com'")["id"]
    c = as_user("admin")
    c.post(f"/api/users/{who}", json={"role": "clerk", "active": True, "approval_limit": None})
    known = c.post(f"/api/users/{who}/reset").json()["password"]  # a clerk's password is shown to the administrator
    r = c.post(f"/api/users/{who}", json={"role": "approver", "active": True, "approval_limit": 100000}).json()
    assert "now a clerk" in c.get("/api/confirmations").json()["items"][-1]["summary"]
    second = agree(as_user("approver")).json()["half"]
    c.cookies.clear()
    assert c.post("/api/login", json={"email": "junior@example.com", "password": known}).status_code == 401
    assert c.post("/api/login", json={"email": "junior@example.com", "password": f"{r['half']}.{second}"}).status_code == 200
    from app.auth import hash_password
    from app.seed import DEMO_PASSWORD

    db.run("update users set password_hash=%s, must_change_password=false where id=%s", hash_password(DEMO_PASSWORD), who)
    db.run("delete from login_failures")


def test_an_unknown_supplier_cannot_be_approved(as_user, send):  # noqa: F811
    iid = send("inv-05", vendor_gstin=gstin("27AAPFZ0939F1Z"), po_number=None, invoice_number="A/1", invoice_date="2026-09-01")
    assert "UNKNOWN_VENDOR" in state(iid)[1]
    assert decide(as_user, iid).status_code == 409 and not see(as_user("approver"), iid)["can_approve"]


def test_suspected_fraud_takes_two_approvers(as_user, send):  # noqa: F811
    iid = send("inv-48", invoice_number="A/2", invoice_date="2026-09-02")
    assert "SUSPICIOUS_TEXT" in state(iid)[1]
    db.run("update users set approval_limit=null where email='junior@example.com'")
    c = as_user("approver")
    assert see(c, iid)["needs_two"]
    assert vote(c, iid).json()["status"] == "needs_review"
    d = see(c, iid)
    assert d["first_approval"] == "Vikram" and not d["can_approve"]
    assert vote(c, iid).status_code == 409 and state(iid)[0] == "needs_review"
    assert vote(as_user("junior"), iid).json()["status"] == "approved"
    db.run("update users set approval_limit=100000 where email='junior@example.com'")


def test_one_person_cannot_load_records_that_clear_an_invoice(as_user, send, inv):  # noqa: F811
    c = as_user("admin")
    load(c, "orders", lines("PO-A3", inv))
    load(c, "receipts", received("PO-A3", inv, "A-3"))
    assert state(send("inv-05", po_number="PO-A3", invoice_number="A/3", invoice_date="2026-09-03")) == ("needs_review", {"ONE_LOADER"})


def test_an_order_changed_to_fit_a_waiting_invoice_does_not_clear_it(as_user, send, inv):  # noqa: F811
    load(as_user("admin"), "orders", lines("PO-A4", inv, rate="1"))
    load(as_user("approver"), "receipts", received("PO-A4", inv, "A-4"))
    iid = send("inv-05", po_number="PO-A4", invoice_number="A/4", invoice_date="2026-09-04")
    assert "PRICE_VARIANCE" in state(iid)[1]
    load(as_user("admin"), "orders", lines("PO-A4", inv))
    drain()
    assert state(iid) == ("needs_review", {"LATE_ORDER"})


@pytest.mark.parametrize("text,accounts,codes", [
    ("A/c No.99887766554433", ["99887766554433"], []), ("A/c-99887766554433", ["99887766554433"], []),
    ("IFSC: ICIC-0004471", [], ["ICIC0004471"]), ("IFSC Code ICIC 0004471", [], ["ICIC0004471"]),
    ("PO-2026-10461", [], []), ("BOLT-0123456", [], []), ("Total 1234567890.00", [], [])])
def test_bank_details_are_found_however_they_are_printed(text, accounts, codes):
    assert bank_details(text) == (accounts, codes)


def test_goods_paid_for_without_an_order_are_not_billed_again_with_one(as_user, send, inv):  # noqa: F811
    first = send("inv-05", po_number=None, invoice_number="A/6", invoice_date="2026-09-06")
    assert "NO_PO" in state(first)[1] and decide(as_user, first).status_code == 200
    load(as_user("admin"), "orders", lines("PO-A6", inv))
    load(as_user("approver"), "receipts", received("PO-A6", inv, "A-6"))
    second = send("inv-05", po_number="PO-A6", invoice_number="A/7", invoice_date="2026-09-07")
    assert state(second) == ("needs_review", {"EARLIER_UNMATCHED"})


def test_every_supplier_in_a_file_is_shown_before_it_is_confirmed(as_user):
    gstins = [gstin(f"27AAPF{a}0939F1Z") for a in "ABCDEG"]
    c = as_user("admin")
    load(c, "suppliers", "Supplier name,GSTIN,Bank account,IFSC,Phone\n" + "".join(
        f"Firm {n},{g},12345678901{n},HDFC0001201,0161 555 010{n}\n" for n, g in enumerate(gstins)))
    item = c.get("/api/confirmations").json()["items"][-1]
    assert len(item["lines"]) == 6 and all(any(g in x for x in item["lines"]) for g in gstins)
    assert agree(as_user("approver"), approve=False).status_code == 200
    assert not db.one("select 1 from vendors where gstin = any(%s)", gstins)


def test_an_unrelated_clause_does_not_make_a_problem_acceptable():
    report = Report(summary="s", suggestion="approve", supplier_message=None, explanations=[
        {"finding": 1, "explanation": "e", "within_agreement": True, "clause_ids": ["gst#1"]}])
    finding = Finding(code="PRICE_VARIANCE", severity="block", title="t", detail="d")
    out = check_report(report, [finding], {"gst#1": {"title": "t", "heading": "h", "body": "b"}}, {"PRICE_VARIANCE": {"ap#2"}})
    assert out["suggestion"] == "review" and not out["explanations"][0]["within_agreement"]


def test_a_bank_change_respects_the_approval_limit(as_user, bank):  # noqa: F811
    iid, vendor = bank
    c = as_user("clerk")
    change = c.post(f"/api/invoices/{iid}/bank-change").json()["id"]
    c.post(f"/api/bank-changes/{change}/call", json={"person": "R Sethi", "confirmed": True})
    db.run("update users set approval_limit=1 where email='junior@example.com'")
    r = as_user("junior").post(f"/api/bank-changes/{change}/decision", json={"approve": True})
    assert r.status_code == 409 and "above your approval limit" in r.json()["detail"]
    db.run("update users set approval_limit=100000 where email='junior@example.com'")


def test_signing_out_ends_the_session_everywhere(as_user):
    c = as_user("clerk")
    old = {"cookie": f"session={c.cookies.get('session')}"}
    assert c.post("/api/logout").status_code == 200
    c.cookies.clear()
    assert c.get("/api/invoices", headers=old).status_code == 401
    assert c.post("/api/logout").status_code == 200


def test_a_rejected_file_can_be_sent_again(as_user, send):  # noqa: F811
    iid = send("inv-23", invoice_number="A/8", invoice_date="2026-09-08")
    pdf = as_user("clerk").get(f"/api/invoices/{iid}/file").content
    again = {"files": {"file": ("again.pdf", pdf)}}
    assert as_user("clerk").post("/api/invoices", **again).status_code == 409
    assert decide(as_user, iid, "reject").status_code == 200
    assert as_user("clerk").post("/api/invoices", **again).status_code == 202


def test_error_traces_are_masked(capsys):
    root = logging.getLogger()
    handler = logging.StreamHandler()
    root.addHandler(handler)
    try:
        mask_logs()
        try:
            raise ValueError("account 50103317395804 of 03AAXFS1204M1Z0")
        except ValueError:
            root.exception("failed")
    finally:
        root.removeHandler(handler)
    out = capsys.readouterr().err
    assert "[ACCOUNT]" in out and "50103317395804" not in out and "03AAXFS1204M1Z0" not in out


def test_guessing_does_not_lock_out_a_browser_its_owner_has_used(client):
    from app.seed import DEMO_PASSWORD

    def sign_in(email, password, **kw):
        return client.post("/api/login", json={"email": email, "password": password}, **kw).status_code

    db.run("delete from login_failures")
    client.cookies.clear()
    assert sign_in("clerk@example.com", DEMO_PASSWORD) == 200
    device = {"cookie": f"device={client.cookies.get('device', path='/api/login')}"}
    client.cookies.clear()
    db.run("insert into login_failures (key) select 'ip:testclient' from generate_series(1, 30)")
    db.run("insert into login_failures (key) select 'email:clerk@example.com' from generate_series(1, 5)")
    assert sign_in("clerk@example.com", DEMO_PASSWORD) == 429  # a browser we have not seen
    assert sign_in("approver@example.com", DEMO_PASSWORD, headers=device) == 429  # the cookie helps only its owner
    client.cookies.clear()
    assert client.get("/api/invoices", headers={"cookie": device["cookie"].replace("device=", "session=")}).status_code == 401
    assert sign_in("clerk@example.com", DEMO_PASSWORD, headers=device) == 200
    client.cookies.clear()
    for _ in range(5):  # guessing on that browser is limited too
        assert sign_in("clerk@example.com", "wrong", headers=device) == 401
    assert sign_in("clerk@example.com", DEMO_PASSWORD, headers=device) == 429
    db.run("delete from login_failures")
    client.cookies.clear()


def test_contract_cases_each_have_exactly_one_problem():
    import json

    from app.matching import match
    from evals.contracts import CASES, build
    from evals.run import DATA

    data = json.loads((DATA / "refs.json").read_text(encoding="utf-8"))
    for n, case in enumerate(CASES):
        invoice, refs = build(n, data)
        found = [f.code for f in match(invoice, refs, buyer_gstin=data["buyer"]["gstin"]).findings]
        assert found == (["FREIGHT"] if case[3] else ["OVER_ORDERED"]), (n, found)
