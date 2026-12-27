import threading

import psycopg
import pytest

from app import db, worker, workflow
from app.config import ROOT

PDF = (ROOT / "data/invoices/inv-02.pdf").read_bytes()


def find(filename):
    return db.one("select id, status from invoices where filename = %s", filename)


def test_everything_needs_a_session(client):
    client.cookies.clear()
    for path in ("/api/me", "/api/invoices", "/api/invoices/5", "/api/invoices/5/file", "/api/quality"):
        assert client.get(path).status_code == 401, path
    assert client.post("/api/invoices", files={"file": PDF}).status_code == 401


def test_requests_from_other_sites_are_blocked(client):
    r = client.post("/api/login", json={"email": "a", "password": "b"}, headers={"x-requested-with": ""})
    assert r.status_code == 403


def test_repeated_wrong_passwords_lock_the_account(client):
    codes = [client.post("/api/login", json={"email": "nobody@example.com", "password": "x"}).status_code
             for _ in range(6)]
    assert codes == [401] * 5 + [429]


def test_clean_clears_and_problems_wait(client):
    assert find("inv-01.pdf")["status"] == "cleared"
    assert find("inv-21.pdf")["status"] == "needs_review"
    assert find("inv-07.pdf")["status"] == "needs_review"  # scan with no reader: a person, not a guess


def test_clerk_cannot_decide(as_user):
    r = as_user("clerk").post(f"/api/invoices/{find('inv-21.pdf')['id']}/decision",
                              json={"action": "approve", "note": "looks fine"})
    assert r.status_code == 403


def test_uploader_cannot_approve_their_own(as_user):
    c = as_user("approver")
    pdf = (ROOT / "data/invoices/inv-22.pdf").read_bytes()
    iid = c.post("/api/invoices", files={"file": ("mine.pdf", pdf)}).json()["id"]
    worker.work_once()
    assert not c.get(f"/api/invoices/{iid}").json()["can_decide"]
    assert c.post(f"/api/invoices/{iid}/decision", json={"action": "approve", "note": "trust me"}).status_code == 403


def test_decision_needs_a_reason_and_happens_once(as_user):
    c, iid = as_user("approver"), find("inv-24.pdf")["id"]
    assert c.post(f"/api/invoices/{iid}/decision", json={"action": "reject", "note": " "}).status_code == 422
    body = {"action": "reject", "note": "Rate was never agreed"}
    codes = []
    threads = [threading.Thread(target=lambda: codes.append(
        c.post(f"/api/invoices/{iid}/decision", json=body).status_code)) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(codes) == [200, 409, 409, 409]
    assert len(db.rows("select 1 from audit_log where invoice_id=%s and action='rejected'", iid)) == 1


def test_unread_document_cannot_be_approved(as_user):
    r = as_user("approver").post(f"/api/invoices/{find('inv-07.pdf')['id']}/decision",
                                 json={"action": "approve", "note": "seems right"})
    assert r.status_code == 409


def test_records_that_changed_force_a_new_look(as_user):
    c, iid = as_user("approver"), find("inv-35.pdf")["id"]
    po = db.one("select po_number from invoices where id=%s", iid)["po_number"]
    db.run("update po_lines set received = 0 where po_number = %s", po)
    seen = c.get(f"/api/invoices/{iid}").json()["version"]
    r = c.post(f"/api/invoices/{iid}/decision", json={"action": "approve", "note": "tax is fine", "seen": seen})
    assert r.status_code == 409 and "being checked again" in r.json()["detail"]
    worker.work_once()
    d = c.get(f"/api/invoices/{iid}").json()
    assert d["status"] == "needs_review" and "QTY_OVER_RECEIVED" in [f["code"] for f in d["match"]["findings"]]
    body = {"action": "approve", "note": "seen it"}
    assert c.post(f"/api/invoices/{iid}/decision", json={**body, "seen": seen}).status_code == 409  # the old result
    assert c.post(f"/api/invoices/{iid}/decision", json={**body, "seen": d["version"]}).status_code == 200


def test_upload_rules(as_user):
    c = as_user("clerk")
    assert c.post("/api/invoices", files={"file": ("a.pdf", b"<html>")}).status_code == 415
    assert c.post("/api/invoices", files={"file": ("a.pdf", b"%PDF-" + b"0" * (10 * 1024 * 1024))}).status_code == 413
    assert c.post("/api/invoices", files={"file": ("a.pdf", PDF)}).status_code == 202
    assert c.post("/api/invoices", files={"file": ("b.pdf", PDF)}).status_code == 409
    worker.work_once()


def test_broken_pdf_reaches_a_person(as_user):
    iid = as_user("clerk").post("/api/invoices", files={"file": ("x.pdf", b"%PDF-1.7 broken")}).json()["id"]
    worker.work_once()
    assert db.one("select status from invoices where id=%s", iid)["status"] == "needs_review"


def test_crash_is_retried_then_handed_over(as_user, monkeypatch):
    c = as_user("clerk")
    pdf = (ROOT / "data/invoices/inv-03.pdf").read_bytes()
    iid = c.post("/api/invoices", files={"file": ("y.pdf", pdf)}).json()["id"]

    def boom(_):
        raise RuntimeError("no")

    monkeypatch.setattr(worker, "process", boom)
    for _ in range(3):
        db.run("update jobs set run_after = now() where invoice_id=%s", iid)
        worker.work_once()
    d = c.get(f"/api/invoices/{iid}").json()
    assert d["status"] == "needs_review" and d["match"]["findings"][0]["code"] == "FAILED"
    monkeypatch.undo()
    assert c.post(f"/api/invoices/{iid}/retry").status_code == 202
    worker.work_once()
    assert db.one("select status from invoices where id=%s", iid)["status"] == "cleared"


def test_workflow_resumes_after_a_crash(as_user, monkeypatch):
    iid = as_user("clerk").post("/api/invoices", files={
        "file": ("z.pdf", (ROOT / "data/invoices/inv-25.pdf").read_bytes())}).json()["id"]
    reads = []
    real = workflow.extract
    monkeypatch.setattr(workflow, "extract", lambda *a, **k: reads.append(1) or real(*a, **k))
    monkeypatch.setattr(workflow, "investigate", lambda *a: 1 / 0)
    worker.work_once()
    monkeypatch.setattr(workflow, "investigate", lambda *a: {"summary": "ok"})
    db.run("update jobs set run_after = now() where invoice_id=%s", iid)
    worker.work_once()
    assert len(reads) == 1  # the paid step did not run twice
    assert db.one("select status from invoices where id=%s", iid)["status"] == "needs_review"


@pytest.mark.parametrize("sql", ["update audit_log set actor='x'", "delete from audit_log", "truncate audit_log"])
def test_audit_log_cannot_be_changed(client, sql):
    with pytest.raises(psycopg.errors.RaiseException):
        db.run(sql)


def test_full_bank_number_is_not_returned(as_user):
    r = as_user("clerk").get(f"/api/invoices/{find('inv-46.pdf')['id']}")
    data = db.one("select data from invoices where id=%s", r.json()["id"])["data"]
    assert data["bank_account"] not in r.text
