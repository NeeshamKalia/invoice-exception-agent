"""Files for Tally and for the auditor, and the figures on the overview page."""

import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from . import db
from .matching import norm_number
from .spreadsheets import workbook

IST = timezone(timedelta(hours=5, minutes=30))
log = logging.getLogger("audit")
READY = "status in ('cleared','approved') and export_id is null"
CHAIN = ("select count(*) as entries, count(*) filter (where hash is distinct from audit_hash(prev, id, invoice_id, "
         "actor, action, detail, at)) + (select abs(entries - (select count(*) from audit_log)) "
         "from audit_head) as broken, (array_agg(hash order by id desc))[1] as seal "
         "from (select *, lag(hash) over (order by id) as prev from audit_log) a")


def integrity() -> dict:
    """Also writes the count and seal to the server's log, which the database's owner cannot rewrite."""
    chain = db.one(CHAIN)
    log.info("audit log: %s entries, %s broken, seal %s", chain["entries"], chain["broken"], chain["seal"])
    return chain


def local(at: datetime | None) -> str:
    return at.astimezone(IST).strftime("%d-%b-%Y %H:%M") if at else ""


def create_export(user: dict) -> int | None:
    """Marks invoices as sent in the same transaction, so none can be in two files."""
    with db.pool().connection() as c, c.transaction():
        new = c.execute("insert into exports (user_id) values (%s) returning id", (user["id"],)).fetchone()["id"]
        ids = [r["id"] for r in c.execute(f"update invoices set export_id = %s where {READY} returning id", (new,))]  # noqa: S608
        if not ids:
            c.execute("delete from exports where id = %s", (new,))
            return None
        db.audit(c, None, user["email"], "exported", export=new, invoices=ids)
        return new


def export_file(export_id: int) -> bytes | None:
    rows = db.rows("select i.*, v.name as vendor, v.gstin from invoices i left join vendors v on v.id = i.vendor_id "
                   "where export_id = %s order by i.id", export_id)
    if not rows:
        return None
    vouchers, items = [], []
    for r in rows:
        d = r["data"]
        party = r["vendor"] or d["vendor_name"]
        money = [Decimal(d[k]) for k in ("taxable", "cgst", "sgst", "igst", "total")]
        vouchers.append([r["invoice_date"], "Purchase", r["invoice_number"], r["invoice_date"], party,
                         r["gstin"] or d["vendor_gstin"] or "", "Purchase Accounts", *money, r["po_number"] or "",
                         f"Checked in Milaan, record {r['id']}"])
        for x in d["lines"]:
            items.append([r["invoice_number"], party, x["sku"] or "", x["description"], x["hsn"] or "",
                          Decimal(x["qty"]), Decimal(x["unit_price"]), Decimal(x["gst_rate"]), Decimal(x["amount"])])
    return workbook({
        "Purchase vouchers": (["Voucher date", "Voucher type", "Supplier invoice no.", "Supplier invoice date",
                               "Party ledger", "Party GSTIN", "Purchase ledger", "Taxable value", "CGST", "SGST", "IGST",
                               "Total", "Order no.", "Narration"], vouchers),
        "Items": (["Supplier invoice no.", "Party ledger", "Item code", "Description", "HSN", "Quantity", "Rate", "GST %",
                   "Amount"], items),
    })


def in_gstr2b(rows: list[dict]) -> dict[int, str]:
    """Whether each invoice is in the GSTR-2B we were given: the credit cannot be claimed until it is."""
    if not db.one("select 1 from gstr2b limit 1"):
        return {r["id"]: "not loaded" for r in rows}
    known = {(x["gstin"], x["number_key"]): x["tax"] for x in db.rows("select gstin, number_key, tax from gstr2b")}
    out = {}
    for r in rows:
        d = r["data"] or {}
        key = (d.get("vendor_gstin"), norm_number(r["invoice_number"] or ""))
        tax = sum(Decimal(d.get(k) or 0) for k in ("cgst", "sgst", "igst"))
        out[r["id"]] = "missing" if key not in known else "matches" if abs(known[key] - tax) <= 1 else "tax differs"
    return out


ACTIONS = {
    "uploaded": "Uploaded", "sent_for_review": "Sent for review", "cleared": "Cleared automatically",
    "approved": "Approved", "rejected": "Rejected", "exported": "Exported", "records_changed": "Checked again",
}


def register(start: date, end: date) -> bytes:
    """Every invoice received in the period with its problems and decision, then the full log behind it."""
    a, b = (datetime.combine(d, datetime.min.time(), IST) for d in (start, end + timedelta(days=1)))
    rows = db.rows("select i.*, v.name as vendor, u.name as uploader, d.name as decider from invoices i "
                   "left join vendors v on v.id = i.vendor_id left join users u on u.id = i.uploaded_by "
                   "left join users d on d.id = i.decided_by where i.status <> 'posted' and i.created_at >= %s "
                   "and i.created_at < %s order by i.id", a, b)
    credit = in_gstr2b(rows)
    state = {"needs_review": "Waiting", "queued": "Waiting", "processing": "Waiting", "cleared": "Cleared automatically",
             "approved": "Approved", "rejected": "Rejected"}
    body = []
    for r in rows:
        problems = [f["title"] for f in (r["match"] or {}).get("findings", [])]
        body.append([r["id"], r["vendor"] or (r["data"] or {}).get("vendor_name") or r["filename"], r["invoice_number"] or "",
                     r["invoice_date"], r["total"], "; ".join(problems), state[r["status"]],
                     "Yes" if r["status"] == "approved" and problems else "", r["decider"] or "", local(r["decided_at"]),
                     r["decision_note"] or "", r["uploader"] or "", local(r["created_at"]), credit[r["id"]]])
    log = db.rows("select a.*, u.name from audit_log a left join users u on u.email = a.actor "
                  "where a.at >= %s and a.at < %s order by a.id", a, b)
    chain = integrity()
    return workbook({
        "Invoices": (["Record", "Supplier", "Invoice no.", "Invoice date", "Total", "Problems found", "Outcome",
                      "Approved despite a problem", "Decided by", "Decided at", "Reason", "Uploaded by", "Uploaded at",
                      "In GSTR-2B"], body),
        "Full log": (["Entry", "Time", "Record", "Person", "Account", "What happened", "Details", "Seal"],
                     [[x["id"], local(x["at"]), x["invoice_id"], x["name"] or "System", x["actor"],
                       ACTIONS.get(x["action"], x["action"].replace("_", " ").capitalize()),
                       "; ".join(f"{k}: {v}" for k, v in x["detail"].items()), x["hash"]] for x in log]),
        "Integrity": (["Check", "Result"], [
            ["Period", f"{start:%d %b %Y} to {end:%d %b %Y}"], ["Entries in the whole log", chain["entries"]],
            ["Entries changed or missing", chain["broken"]], ["Latest seal", chain["seal"] or ""],
            ["What the seal proves", "Keep this file. If any earlier entry is changed later, the seals stop matching it."],
        ]),
    })


def overview(user: dict) -> dict:
    month = datetime.now(IST).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    now = db.one("select count(*) as checked, count(*) filter (where status='cleared') as cleared, "
                 "count(*) filter (where status='approved') as approved, count(*) filter (where status='rejected') as rejected, "
                 "coalesce(sum(total) filter (where status='rejected'), 0) as rejected_value "
                 "from invoices where status not in ('posted','queued','processing') and created_at >= %s", month)
    waiting = db.one("select count(*) as n, count(*) filter (where priority = 0) as urgent, min(created_at) as oldest, "
                     "coalesce(sum(total), 0) as value from invoices where status='needs_review' and held_at is null")
    return {
        "since": month, "month": now, "waiting": waiting,
        "held": db.one("select count(*) as n from invoices where status='needs_review' and held_at is not null")["n"],
        "found": db.rows("select f->>'code' as code, min(f->>'title') as title, count(distinct i.id) as n "
                         "from invoices i, jsonb_array_elements(i.match->'findings') f where i.created_at >= %s "
                         "and i.status <> 'posted' group by 1 order by 3 desc, 1", month),
        "bank_changes": db.rows(
            "select b.id, b.status, b.invoice_id, v.name as vendor, b.called_by = %s as mine from bank_changes b "
            "join vendors v on v.id = b.vendor_id where b.status in ('open','confirmed') order by b.id", user["id"]),
        "to_export": db.one(f"select count(*) as n from invoices where {READY}")["n"],  # noqa: S608
        "loaded": {r["kind"]: r["at"] for r in db.rows("select kind, max(at) as at from imports group by kind")},
    }
