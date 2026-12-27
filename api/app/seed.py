"""Loads reference records, the policy index and, in development, demo users and sample invoices."""

import hashlib
import json

from . import db, retrieval, storage
from .auth import hash_password
from .config import ROOT, settings

DATA = ROOT / "data"
DEMO_PASSWORD = "demo-only-password"  # noqa: S105 - refused in production by config.py
USERS = [("clerk@example.com", "Asha", "clerk", None), ("approver@example.com", "Vikram", "approver", None),
         ("junior@example.com", "Meher", "approver", 100_000), ("admin@example.com", "Gurpreet", "admin", None)]
PHONES = {"V01": "0161 555 0101", "V02": "080 5550 0102", "V03": "022 5550 0103", "V04": "0129 555 0104",
          "V05": "0181 555 0105", "V06": "011 5550 0106"}
SAMPLES = [1, 11, 15, 18, 21, 24, 26, 31, 35, 38, 41, 43, 46, 48, 49, 7]


def refs() -> dict:
    return json.loads((DATA / "refs.json").read_text(encoding="utf-8"))


def submit(pdf: bytes, filename: str, user: dict) -> int | None:
    """Stores a PDF and queues it. None when the same file is already here."""
    key = hashlib.sha256(pdf).hexdigest()
    storage.put(key, pdf)
    with db.pool().connection() as c, c.transaction():
        # A file that was rejected may be sent again: rejecting by mistake must not be final. It is checked from the start.
        c.execute("update invoices set sha256=null where sha256=%s and status='rejected'", (key,))
        row = c.execute("insert into invoices (sha256, filename, file_key, status, uploaded_by) "
                        "values (%s,%s,%s,'queued',%s) on conflict (sha256) do nothing returning id",
                        (key, filename, key, user["id"])).fetchone()
        if not row:
            return None
        c.execute("insert into jobs (invoice_id) values (%s)", (row["id"],))
        db.audit(c, row["id"], user["email"], "uploaded", filename=filename)
        return row["id"]


def load_records(c) -> None:
    data = refs()
    for v in data["vendors"]:
        c.execute("insert into vendors (id, name, gstin, bank_account, ifsc) values (%(id)s,%(name)s,%(gstin)s,%(bank_account)s,%(ifsc)s) "
                  "on conflict do nothing", v)
    for po in data["purchase_orders"]:
        for n, x in enumerate(po["lines"], 1):
            c.execute("insert into po_lines (po_number, line_no, vendor_id, sku, description, hsn, qty, unit_price, "
                      "gst_rate, received) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict do nothing",
                      (po["number"], n, po["vendor_id"], x["sku"], x["description"], x["hsn"], x["qty"],
                       x["unit_price"], x["gst_rate"], x["received"]))
    for h in data["history"]:
        c.execute("insert into invoices (status, vendor_id, invoice_number, invoice_date, total) "
                  "values ('posted',%(vendor_id)s,%(invoice_number)s,%(invoice_date)s,%(total)s)", h)


def prepare() -> None:
    s = settings()
    if not s.buyer_gstin:
        if s.production:
            raise RuntimeError("BUYER_GSTIN is required in production")
        s.buyer_gstin = refs()["buyer"]["gstin"]
    retrieval.ensure_index()
    if not s.seed_demo:
        return
    fresh = not db.one("select 1 from users limit 1")
    with db.pool().connection() as c, c.transaction():
        if fresh:
            load_records(c)
        for vendor, phone in PHONES.items():
            c.execute("update vendors set phone = %s where id = %s and phone is null", (phone, vendor))
        for email, name, role, limit in USERS:
            if not c.execute("select 1 from users where email = %s", (email,)).fetchone():
                c.execute("insert into users (email, name, role, approval_limit, password_hash) values (%s,%s,%s,%s,%s)",
                          (email, name, role, limit, hash_password(DEMO_PASSWORD)))
    if not fresh:
        return
    clerk = db.one("select * from users where role = 'clerk'")
    for n in SAMPLES:
        path = DATA / "invoices" / f"inv-{n:02d}.pdf"
        submit(path.read_bytes(), path.name, clerk)
