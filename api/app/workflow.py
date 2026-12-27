"""The LangGraph workflow: read, match, explain, then either clear or wait for a person.

State is checkpointed in Postgres after every step, so a crash resumes where it stopped and the
wait for a decision survives restarts. Nothing here pays anyone."""

import hashlib
import json
import logging
from decimal import Decimal
from functools import lru_cache
from typing import TypedDict

from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from psycopg.types.json import Jsonb

from . import db, storage
from .config import settings
from .extraction import Unreadable, extract
from .investigate import investigate
from .matching import match, norm_number, priority
from .models import Finding, Invoice, LooseLine, MatchResult, PastInvoice, POLine, PurchaseOrder, Refs, Vendor

log = logging.getLogger("workflow")


class State(TypedDict, total=False):
    invoice_id: int
    invoice: dict | None
    document_findings: list[dict]
    match: dict
    engine: str


class Conflict(Exception):
    """The decision no longer applies: someone else decided, or the records changed."""


def load_refs(conn, inv: Invoice, invoice_id: int) -> Refs:
    refs = Refs()
    if v := conn.execute("select * from vendors where gstin = %s", (inv.vendor_gstin,)).fetchone():
        refs.vendor = Vendor(**v)
    if inv.po_number:
        lines = conn.execute("select * from po_lines where upper(po_number) = upper(%s) order by line_no",
                             (inv.po_number,)).fetchall()
        if lines:
            number = lines[0]["po_number"]
            billed: dict[str, Decimal] = {}
            unplaced = []
            for r in conn.execute("select invoice_number, match from invoices where "
                                  "regexp_replace(upper(po_number), '[^A-Z0-9]', '', 'g') = %s and id <> %s "
                                  "and status in ('cleared','approved')", (norm_number(number), invoice_id)):
                for m in (r["match"] or {}).get("lines", []):
                    if m["ordered"] is None:
                        unplaced.append(r["invoice_number"])
                        continue
                    key = norm_number(m["sku"])
                    billed[key] = billed.get(key, Decimal(0)) + Decimal(m["invoiced"])
            for x in lines:
                x["billed"] += billed.get(norm_number(x["sku"]), 0)
            refs.po = PurchaseOrder(number=number, vendor_id=lines[0]["vendor_id"], lines=[POLine(**x) for x in lines],
                                    unplaced=sorted(set(unplaced)))
            who = loaders(conn, number)
            refs.loaders = [u["id"] for u in who]
            by = conn.execute("select exists (select 1 from po_lines p join receipts r on r.po_number = p.po_number "
                              "and r.imported_by = p.imported_by where p.po_number = %s) as one, "
                              "exists (select 1 from po_lines p join invoices i on i.id = %s where p.po_number = %s "
                              "and p.loaded_at > i.created_at) as late", (number, invoice_id, number)).fetchone()
            refs.one_loader, refs.late_order = by["one"], by["late"]
            refs.loader_limit = min((u["approval_limit"] for u in who if u["approval_limit"] is not None), default=None)
            refs.po_vendor = Vendor(**conn.execute("select * from vendors where id = %s",
                                                   (lines[0]["vendor_id"],)).fetchone())
    if refs.vendor:
        refs.history = [PastInvoice(**h) for h in conn.execute(
            "select invoice_number, invoice_date, total, status from invoices "
            "where (vendor_id = %s or data->>'vendor_gstin' = %s) and id <> %s "
            "and invoice_number is not null and total is not null and status <> 'rejected' "
            "and (id < %s or status in ('cleared','approved','posted'))",
            (refs.vendor.id, refs.vendor.gstin, invoice_id, invoice_id))]
        refs.loose = [LooseLine(**x) for x in conn.execute(
            "select i.invoice_number, m->>'sku' as sku, m->>'description' as description, m->>'invoiced' as qty, "
            "m->>'invoice_price' as price from invoices i, jsonb_array_elements(i.match->'lines') m "
            "where (i.vendor_id = %s or i.data->>'vendor_gstin' = %s) and i.id <> %s and i.status in ('cleared','approved') "
            "and m->>'ordered' is null", (refs.vendor.id, refs.vendor.gstin, invoice_id))]
    this = conn.execute("select uploaded_by, held_at from invoices where id = %s", (invoice_id,)).fetchone()
    refs.own_records = this["uploaded_by"] in refs.loaders
    refs.held = this["held_at"] is not None
    return refs


def loaders(conn, po_number: str | None) -> list[dict]:
    """The people whose files this order and its receipts came from."""
    return conn.execute("select id, approval_limit from users where id in (select imported_by from po_lines where "
                        "upper(po_number) = upper(%s) union select imported_by from receipts where upper(po_number) = upper(%s))",
                        (po_number, po_number)).fetchall()


def version(result: dict | None) -> str:
    """Identifies what an approver was looking at, so a decision cannot apply to a result they never saw."""
    return hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()[:16] if result else ""


def _match(conn, inv: Invoice, refs: Refs) -> MatchResult:
    r = db.rules(conn)
    return match(inv, refs, buyer_gstin=settings().buyer_gstin, tolerance_pct=r["price_tolerance_pct"],
                 auto_clear_limit=r["auto_clear_limit"])


def _save_match(conn, state: "State", result: MatchResult) -> None:
    result.findings.sort(key=lambda f: priority(f.code))  # what may be fraud comes first
    conn.execute("update invoices set match = %s, engine = %s, priority = %s where id = %s",
                 (Jsonb(result.model_dump(mode="json")), state["engine"],
                  min((priority(f.code) for f in result.findings), default=2), state["invoice_id"]))


def read_node(state: State) -> State:
    key = db.one("select file_key from invoices where id = %s", state["invoice_id"])["file_key"]
    try:
        inv, findings, engine = extract(storage.get(key), invoice_id=state["invoice_id"],
                                        max_pages=settings().max_pages)
    except Unreadable as e:
        return {"invoice": None, "engine": "none", "document_findings": [Finding(
            code="UNREADABLE", severity="block", title="Could not read this document",
            detail=f"Reason: {e}. Ask the supplier for a text PDF or process it by hand.").model_dump(mode="json")]}
    return {"invoice": inv.model_dump(mode="json"), "engine": engine,
            "document_findings": [f.model_dump(mode="json") for f in findings]}


def match_node(state: State) -> State:
    doc = [Finding(**f) for f in state["document_findings"]]
    if state["invoice"] is None:
        result = MatchResult(findings=doc, lines=[])
        with db.pool().connection() as c:
            _save_match(c, state, result)
        return {"match": result.model_dump(mode="json")}
    inv = Invoice(**state["invoice"])
    with db.pool().connection() as c:
        refs = load_refs(c, inv, state["invoice_id"])
        result = _match(c, inv, refs)
        result.findings = doc + result.findings
        c.execute("update invoices set vendor_id=%s, invoice_number=%s, invoice_date=%s, po_number=%s, total=%s, "
                  "data=%s where id=%s",
                  (refs.vendor.id if refs.vendor else None, inv.invoice_number, inv.invoice_date,
                   refs.po.number if refs.po else inv.po_number, inv.total, Jsonb(state["invoice"]),
                   state["invoice_id"]))
        _save_match(c, state, result)
    return {"match": result.model_dump(mode="json")}


def explain_node(state: State) -> State:
    if state["invoice"]:
        inv, result = Invoice(**state["invoice"]), MatchResult(**state["match"])
        with db.pool().connection() as c:
            refs = load_refs(c, inv, state["invoice_id"])
        db.run("update invoices set report = %s where id = %s",
               Jsonb(investigate(inv, result, refs, state["invoice_id"])), state["invoice_id"])
    return {}


def wait_node(state: State) -> State:
    interrupt({"invoice_id": state["invoice_id"]})
    return {}


# While one of these stands, no reason is good enough. The text tells the approver what to do instead.
LOCKED = {
    "FAILED": "This document was not processed, so it cannot be approved here. Try again, or reject it.",
    "UNREADABLE": "This document was not read, so it cannot be approved here. Read it again, or reject it.",
    "SEVERAL_INVOICES": "Only the first invoice in this file was checked. Reject it and upload each invoice on its own.",
    "BANK_CHANGED": "The bank details are not ours. Phone the supplier and have a second person confirm the change, "
                    "or reject the invoice.",
    "NEW_SUPPLIER": "This supplier is new. A second approver or administrator has to confirm it on the home page first.",
    "UNKNOWN_VENDOR": "This supplier is not on record, so nobody has checked who would be paid. An administrator has to add it first.",
    "GSTIN_INVALID": "The supplier cannot be identified without a valid GSTIN. Ask for a corrected invoice, or reject this one.",
}
# These may be fraud. A reason can be good enough, but not on one person's word.
TWO_PEOPLE = {"DUPLICATE", "SUSPICIOUS_TEXT", "OWN_RECORDS"}
APPROVED_FIRST = "You have approved this. It may be fraud or a double payment, so a second approver has to agree."


LOADED = "You loaded this order or its receipts, so someone else has to approve the invoice."


def locked(findings: list[dict]) -> str | None:
    return next((LOCKED[f["code"]] for f in findings if f["code"] in LOCKED), None)


def recheck(conn, where: str, *args) -> int:
    """Sends waiting invoices back to matching because our records changed. What was read is kept."""
    # The condition is always written in this codebase, never taken from a request.
    conn.execute("select pg_advisory_xact_lock(7004)")  # see _hand_over
    sql = f"update invoices set status='processing' where status='needs_review' and data is not null and ({where}) returning id"  # noqa: S608
    ids = [r["id"] for r in conn.execute(sql, args)]
    if ids:
        conn.execute("update jobs set done=false, attempts=0, locked_until=null, run_after=now() "
                     "where invoice_id = any(%s)", (ids,))
        for i in ids:  # last, because the log is one queue: whoever writes to it holds up the others until they commit
            db.audit(conn, i, "system", "records_changed")
    return len(ids)


def settle(invoice_id: int, status: str, actor: str, *, was: str, user: dict | None = None, note=None,
           seen: str | None = None) -> bool | None:
    """Matches again under a lock, then changes status and writes the audit entry in one transaction.
    Returns False, changing nothing, if the findings are no longer the ones that were shown, and None if a second
    approver still has to agree."""
    with db.pool().connection() as c, c.transaction():
        row = c.execute("select status, data, match from invoices where id=%s", (invoice_id,)).fetchone()
        shown = row["match"]["findings"] if row["match"] else []
        if status != "rejected":
            if user and (not row["match"] or version(row["match"]) != seen):
                raise Conflict("The result changed while this page was open. Look at the new result, then decide.")
            if stop := locked(shown):
                raise Conflict(stop)
            if not row["data"]:
                raise Conflict(LOCKED["UNREADABLE"])
            inv = Invoice(**row["data"])
            if user and user["approval_limit"] is not None and inv.total > user["approval_limit"]:
                raise Conflict("This invoice is above your approval limit. Someone with a higher limit has to approve it.")
            # One settlement at a time per supplier and order: two invoices must not claim one receipt.
            for key in sorted({inv.vendor_gstin or "none", (inv.po_number or "none").upper()}):
                c.execute("select pg_advisory_xact_lock(hashtext(%s))", (key,))
            refs = load_refs(c, inv, invoice_id)
            if user and user["id"] in refs.loaders:
                raise Conflict(LOADED)
            now = _match(c, inv, refs).model_dump(mode="json")["findings"]
            # A person who approves an invoice on hold has decided to end the hold.
            if any(f not in shown and not (user and f["code"] == "ON_HOLD") for f in now):
                return False
            if user and TWO_PEOPLE & {f["code"] for f in shown}:
                # Read again: the lock above may have waited for the first approver.
                first = c.execute("select first_approver, first_seen from invoices where id=%s and status=%s",
                                  (invoice_id, was)).fetchone()
                if first and first["first_seen"] == seen and first["first_approver"] == user["id"]:
                    raise Conflict(APPROVED_FIRST)
                if first and first["first_seen"] != seen:
                    c.execute("update invoices set first_approver=%s, first_seen=%s where id=%s", (user["id"], seen, invoice_id))
                    db.audit(c, invoice_id, actor, "first_approval", note=note)
                    return None
        if not c.execute("update invoices set status=%s, decided_by=%s, decided_at=now(), decision_note=%s "
                         "where id=%s and status=%s", (status, user and user["id"], note, invoice_id, was)).rowcount:
            current = c.execute("select status from invoices where id=%s", (invoice_id,)).fetchone()["status"]
            if user is None and current == status:
                return True  # a crash after this commit, before the checkpoint: already done
            raise Conflict("This invoice has already been decided.")
        db.audit(c, invoice_id, actor, status, **({"note": note} if note else {}))
    return True


def clear_node(state: State) -> Command:
    if settle(state["invoice_id"], "cleared", "system", was="processing"):
        return Command(goto=END)
    return Command(goto="match")


@lru_cache
def graph():
    saver = PostgresSaver(db.pool())
    saver.setup()
    g = StateGraph(State)
    g.add_node("read", read_node)
    g.add_node("match", match_node)
    g.add_node("explain", explain_node)
    g.add_node("wait", wait_node)
    g.add_node("clear", clear_node, destinations=("match", END))
    g.add_edge(START, "read")
    g.add_edge("read", "match")
    # The only route to "clear" is an empty findings list produced by code.
    g.add_conditional_edges("match", lambda s: "explain" if s["match"]["findings"] else "clear", ["explain", "clear"])
    g.add_edge("explain", "wait")
    g.add_edge("wait", END)
    return g.compile(checkpointer=saver)


def _config(invoice_id: int) -> dict:
    # Reading a document again starts a new run, so the old one stays as it was.
    run = db.one("select run from invoices where id = %s", invoice_id)["run"]
    return {"configurable": {"thread_id": f"invoice-{invoice_id}" + (f"-{run}" if run else "")}, "recursion_limit": 30}


def _hand_over(invoice_id: int, document_findings: list[dict]) -> bool:
    """Passes the invoice to a person, unless our records changed while it was being explained. The lock is the one
    recheck takes, so a change lands either before this looks or after the invoice is waiting."""
    with db.pool().connection() as c, c.transaction():
        c.execute("select pg_advisory_xact_lock(7004)")
        row = c.execute("select status, data, match from invoices where id=%s", (invoice_id,)).fetchone()
        if row["status"] != "processing":
            return True
        found = row["match"]["findings"]
        if row["data"]:
            inv = Invoice(**row["data"])
            now = _match(c, inv, load_refs(c, inv, invoice_id)).model_dump(mode="json")["findings"]
            if _sorted(found) != _sorted(_plain(document_findings) + now):
                return False
        c.execute("update invoices set status='needs_review' where id=%s", (invoice_id,))
        db.audit(c, invoice_id, "system", "sent_for_review", findings=[f["code"] for f in found])
    return True


def _sorted(findings: list[dict]) -> list[str]:
    return sorted(json.dumps(f, sort_keys=True) for f in findings)


def _plain(findings: list[dict]) -> list[dict]:
    return [Finding(**f).model_dump(mode="json") for f in findings]


def process(invoice_id: int) -> None:
    """Starts the workflow, continues it after a crash, or matches again when records changed."""
    config = _config(invoice_id)
    before = graph().get_state(config)
    row = db.one("select status, match from invoices where id = %s", invoice_id)
    # Match again, keeping what was read, when records changed or when a retry has cleared the last result.
    again = "document_findings" in before.values and (row["match"] is None or before.next == ("wait",))
    if row["status"] == "processing" and again:
        graph().update_state(config, {}, as_node="read")
    graph().invoke(None if before.next or again else {"invoice_id": invoice_id}, config)
    for _ in range(3):
        after = graph().get_state(config)
        if after.next != ("wait",) or _hand_over(invoice_id, after.values["document_findings"]):
            return
        graph().update_state(config, {}, as_node="read")
        graph().invoke(None, config)
    raise RuntimeError("records kept changing while this invoice was checked")


def decide(invoice_id: int, *, action: str, note: str, user: dict, seen: str) -> str:
    """The database transaction is the decision. Closing the workflow afterwards is bookkeeping, so a
    failure there cannot lose or repeat it."""
    status = "approved" if action == "approve" else "rejected"
    done = settle(invoice_id, status, user["email"], was="needs_review", user=user, note=note, seen=seen)
    if done is None:
        return "needs_review"
    if not done:
        with db.pool().connection() as c, c.transaction():
            recheck(c, "id = %s", invoice_id)
        raise Conflict("Our records changed since this invoice was checked. It is being checked again: "
                       "review the new result.")
    try:
        if graph().get_state(_config(invoice_id)).next == ("wait",):
            graph().invoke(Command(resume=True), _config(invoice_id))
    except Exception:
        log.exception("could not close the workflow for invoice %s", invoice_id)
    return status
