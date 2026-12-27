"""Changes that would let one administrator act alone wait here until a second approver or administrator agrees:
new suppliers, supplier phone numbers, approver and administrator accounts, their passwords, and looser rules."""

import secrets

from psycopg.types.json import Jsonb

from . import auth, db
from .workflow import Conflict, recheck


def temporary_password() -> str:
    return "-".join(secrets.token_hex(3) for _ in range(3))


def ask(c, kind: str, subject: str, summary: str, payload: dict, user: dict) -> None:
    """A newer request about the same thing replaces the one that is waiting."""
    c.execute("update confirmations set status='replaced', closed_at=now() where kind=%s and subject=%s and status='waiting'",
              (kind, subject))
    c.execute("insert into confirmations (kind, subject, summary, payload, requested_by) values (%s,%s,%s,%s,%s)",
              (kind, subject, summary, Jsonb(payload), user["id"]))
    db.audit(c, None, user["email"], "confirmation_asked", request=summary)


def waiting(user: dict) -> list[dict]:
    return db.rows("select f.id, f.kind, f.summary, f.requested_at, u.name as requester, "
                   "f.payload->'lines' as lines, f.requested_by = %s as mine, "
                   "(f.kind in ('access','password') and f.subject = %s) as about_me "
                   "from confirmations f join users u on u.id = f.requested_by where f.status = 'waiting' order by f.id",
                   user["id"], str(user["id"]))


def decide(request_id: int, user: dict, *, approve: bool) -> str | None:
    """Returns the second half of a temporary password when there is one. Whoever asked has the first half, so neither
    of them can sign in as the new person."""
    second = None
    with db.pool().connection() as c, c.transaction():
        row = c.execute("select * from confirmations where id=%s for update", (request_id,)).fetchone()
        if not row or row["status"] != "waiting":
            raise Conflict("This request has already been dealt with.")
        kind, p = row["kind"], row["payload"]
        if approve and user["id"] == row["requested_by"]:
            raise Conflict("You asked for this, so a different person has to confirm it.")
        if approve and kind in ("access", "password") and row["subject"] == str(user["id"]):
            raise Conflict("This is about your own account, so a different person has to confirm it.")
        c.execute("update confirmations set status=%s, closed_by=%s, closed_at=now() where id=%s",
                  ("confirmed" if approve else "refused", user["id"], request_id))
        if approve and kind == "phone":
            c.execute("update vendors set phone=%s, phone_changed_at=now() where id=%s", (p["phone"], row["subject"]))
        elif approve and kind == "suppliers":
            c.execute("update vendors set confirmed=true where gstin = any(%s)", (p["gstins"],))
            recheck(c, "data->>'vendor_gstin' = any(%s)", p["gstins"])
        elif kind == "suppliers":  # refused: remove those nothing refers to. The rest stay unconfirmed and locked.
            c.execute("delete from vendors v where gstin = any(%s) and not confirmed "
                      "and not exists (select 1 from invoices where vendor_id = v.id) "
                      "and not exists (select 1 from po_lines where vendor_id = v.id) "
                      "and not exists (select 1 from bank_changes where vendor_id = v.id)", (p["gstins"],))
        elif approve and kind == "access":
            c.execute("update users set role=%s, approval_limit=%s, active=%s, session_version=session_version+1 where id=%s",
                      (p["role"], p["limit"], p["active"], int(row["subject"])))
        elif approve and kind == "rules":
            save_rules(c, p)
        if approve and p.get("first"):
            second = auth.half()
            auth.set_hash(c, int(row["subject"]), p["first"] + "|" + auth.hash_password(second), temporary=True)
        db.audit(c, None, user["email"], "confirmed" if approve else "refused", request=row["summary"])
    return second


def save_rules(c, new: dict) -> None:
    for key in ("price_tolerance_pct", "auto_clear_limit"):
        c.execute("insert into rules values (%s,%s) on conflict (key) do update set value = excluded.value", (key, new[key]))
