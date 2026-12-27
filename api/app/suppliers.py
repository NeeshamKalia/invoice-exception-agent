"""Bank changes. New details are used only after someone phones the supplier on the number we already had and a
different person approves. Until then every invoice showing them is locked."""

from . import confirm, db
from .workflow import Conflict, recheck

OPEN = "('open','confirmed')"


def request_change(invoice_id: int, user: dict) -> int:
    with db.pool().connection() as c, c.transaction():
        row = c.execute("select vendor_id, data, match, status from invoices where id = %s", (invoice_id,)).fetchone()
        codes = {f["code"] for f in (row["match"] or {}).get("findings", [])}
        data = row["data"] or {}
        if row["status"] != "needs_review" or "BANK_CHANGED" not in codes or not row["vendor_id"]:
            raise Conflict("This invoice has no bank change to check.")
        if not data.get("bank_account") or not data.get("ifsc"):
            raise Conflict("The new account number or IFSC could not be read in full. Ask the supplier for a clear invoice.")
        others = {*data.get("printed_accounts", []), data["bank_account"]}
        vendor = c.execute("select * from vendors where id = %s for update", (row["vendor_id"],)).fetchone()
        if len(others - {vendor["bank_account"]}) > 1:
            raise Conflict("The invoice shows more than one unknown account. Reject it and phone the supplier.")
        if c.execute(f"select 1 from bank_changes where vendor_id = %s and status in {OPEN}",  # noqa: S608
                     (vendor["id"],)).fetchone():
            raise Conflict("A bank change for this supplier is already being checked.")
        new = c.execute("insert into bank_changes (vendor_id, invoice_id, bank_account, ifsc, requested_by) "
                        "values (%s,%s,%s,%s,%s) returning id",
                        (vendor["id"], invoice_id, data["bank_account"], data["ifsc"], user["id"])).fetchone()["id"]
        db.audit(c, invoice_id, user["email"], "bank_check_started", account="ending " + data["bank_account"][-4:])
        return new


def _open(c, change_id: int, status: str) -> dict:
    row = c.execute("select b.*, v.phone as vendor_phone, v.phone_changed_at from bank_changes b "
                    "join vendors v on v.id = b.vendor_id where b.id = %s for update", (change_id,)).fetchone()
    if not row:
        raise Conflict("This bank change does not exist.")
    if row["status"] != status:
        raise Conflict("This bank change has already moved on. Reload the page.")
    return row


def record_call(change_id: int, user: dict, *, person: str, note: str, confirmed: bool) -> None:
    with db.pool().connection() as c, c.transaction():
        row = _open(c, change_id, "open")
        if not row["vendor_phone"]:
            raise Conflict("There is no phone number on record for this supplier. An administrator has to add one first.")
        if row["phone_changed_at"] and row["phone_changed_at"] > row["requested_at"]:
            raise Conflict("The phone number was changed after this check started. Reject this change and start again.")
        # The number comes from our records, never from the request: a number on a false invoice reaches the fraudster.
        c.execute("update bank_changes set phone=%s, person=%s, note=%s, called_by=%s, called_at=now(), status=%s, "
                  "closed_by=%s, closed_at=case when %s then null else now() end where id=%s",
                  (row["vendor_phone"], person, note, user["id"], "confirmed" if confirmed else "rejected",
                   None if confirmed else user["id"], confirmed, change_id))
        db.audit(c, row["invoice_id"], user["email"], "bank_call_confirmed" if confirmed else "bank_call_denied",
                 phone=row["vendor_phone"], person=person, note=note)


def close(change_id: int, user: dict, *, approve: bool) -> int:
    with db.pool().connection() as c, c.transaction():
        row = _open(c, change_id, "confirmed")
        if approve and user["id"] == row["called_by"]:
            raise Conflict("You made the call, so a different person has to approve the change.")
        total = c.execute("select total from invoices where id=%s", (row["invoice_id"],)).fetchone()["total"]
        if approve and user["approval_limit"] is not None and total and total > user["approval_limit"]:
            raise Conflict("The invoice behind this change is above your approval limit. Someone with a higher limit has to approve it.")
        c.execute("update bank_changes set status=%s, closed_by=%s, closed_at=now() where id=%s",
                  ("approved" if approve else "rejected", user["id"], change_id))
        checked = 0
        if approve:
            c.execute("update vendors set bank_account=%s, ifsc=%s where id=%s",
                      (row["bank_account"], row["ifsc"], row["vendor_id"]))
            checked = recheck(c, "vendor_id = %s", row["vendor_id"])
        db.audit(c, row["invoice_id"], user["email"], "bank_change_approved" if approve else "bank_change_rejected",
                 supplier=row["vendor_id"], account="ending " + row["bank_account"][-4:])
        return checked


def set_phone(vendor_id: str, phone: str, user: dict) -> None:
    with db.pool().connection() as c, c.transaction():
        old = c.execute("select name, phone from vendors where id = %s for update", (vendor_id,)).fetchone()
        if not old:
            raise Conflict("This supplier does not exist.")
        # This number is what stops a false bank change, so one person cannot replace it.
        confirm.ask(c, "phone", vendor_id, f"Change the phone number for {old['name']} from {old['phone'] or 'none'} to {phone}",
                    {"phone": phone}, user)
