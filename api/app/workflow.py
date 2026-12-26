"""The LangGraph workflow: read, match, explain, then either clear or wait for a person.

State is checkpointed in Postgres after every step, so a crash resumes where it stopped and the
wait for a decision survives restarts. Nothing here pays anyone."""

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
from .matching import match, norm_number
from .models import Finding, Invoice, MatchResult, PastInvoice, POLine, PurchaseOrder, Refs, Vendor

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
            for r in conn.execute("select invoice_number, match from invoices where po_number = %s and id <> %s "
                                  "and status in ('cleared','approved')", (number, invoice_id)):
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
            refs.po_vendor = Vendor(**conn.execute("select * from vendors where id = %s",
                                                   (lines[0]["vendor_id"],)).fetchone())
    if refs.vendor:
        refs.history = [PastInvoice(**h) for h in conn.execute(
            "select invoice_number, invoice_date, total, status from invoices where vendor_id = %s and id <> %s "
            "and invoice_number is not null and total is not null and status <> 'rejected' "
            "and (id < %s or status in ('cleared','approved','posted'))",
            (refs.vendor.id, invoice_id, invoice_id))]
    return refs


def _match(inv: Invoice, refs: Refs) -> MatchResult:
    s = settings()
    return match(inv, refs, buyer_gstin=s.buyer_gstin, tolerance_pct=s.price_tolerance_pct,
                 auto_clear_limit=s.auto_clear_limit)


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
        db.run("update invoices set match = %s, engine = %s where id = %s",
               Jsonb(result.model_dump(mode="json")), state["engine"], state["invoice_id"])
        return {"match": result.model_dump(mode="json")}
    inv = Invoice(**state["invoice"])
    with db.pool().connection() as c:
        refs = load_refs(c, inv, state["invoice_id"])
        result = _match(inv, refs)
        result.findings = doc + result.findings
        c.execute("update invoices set vendor_id=%s, invoice_number=%s, invoice_date=%s, po_number=%s, total=%s, "
                  "data=%s, match=%s, engine=%s where id=%s",
                  (refs.vendor.id if refs.vendor else None, inv.invoice_number, inv.invoice_date,
                   refs.po.number if refs.po else inv.po_number, inv.total, Jsonb(state["invoice"]),
                   Jsonb(result.model_dump(mode="json")), state["engine"], state["invoice_id"]))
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
    with db.pool().connection() as c, c.transaction():
        if c.execute("update invoices set status='needs_review' where id=%s and status='processing'",
                     (state["invoice_id"],)).rowcount:
            db.audit(c, state["invoice_id"], "system", "sent_for_review",
                     findings=[f["code"] for f in state["match"]["findings"]])
    interrupt({"invoice_id": state["invoice_id"]})
    return {}


def settle(invoice_id: int, status: str, actor: str, *, was: str, user_id=None, note=None) -> bool:
    """Matches again under a lock, then changes status and writes the audit entry in one transaction.
    Returns False, changing nothing, if the findings are no longer the ones that were shown."""
    with db.pool().connection() as c, c.transaction():
        row = c.execute("select status, data, match from invoices where id=%s", (invoice_id,)).fetchone()
        shown = row["match"]["findings"] if row["match"] else []
        if status != "rejected":
            if not row["data"] or any(f["code"] == "FAILED" for f in shown):
                raise Conflict("This document was not fully processed, so it cannot be approved here.")
            inv = Invoice(**row["data"])
            # One settlement at a time per supplier and order: two invoices must not claim one receipt.
            for key in sorted({inv.vendor_gstin or "none", (inv.po_number or "none").upper()}):
                c.execute("select pg_advisory_xact_lock(hashtext(%s))", (key,))
            now = _match(inv, load_refs(c, inv, invoice_id)).model_dump(mode="json")["findings"]
            if any(f not in shown for f in now):
                return False
        if not c.execute("update invoices set status=%s, decided_by=%s, decided_at=now(), decision_note=%s "
                         "where id=%s and status=%s", (status, user_id, note, invoice_id, was)).rowcount:
            current = c.execute("select status from invoices where id=%s", (invoice_id,)).fetchone()["status"]
            if user_id is None and current == status:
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
    return {"configurable": {"thread_id": f"invoice-{invoice_id}"}, "recursion_limit": 30}


def process(invoice_id: int) -> None:
    """Starts the workflow, continues it after a crash, or matches again when records changed."""
    config = _config(invoice_id)
    waiting_at = graph().get_state(config).next
    status = db.one("select status from invoices where id = %s", invoice_id)["status"]
    if waiting_at == ("wait",) and status == "processing":
        graph().update_state(config, {}, as_node="read")  # go back to matching, keep what was read
    graph().invoke(None if waiting_at else {"invoice_id": invoice_id}, config)


def decide(invoice_id: int, *, action: str, note: str, user: dict) -> str:
    """The database transaction is the decision. Closing the workflow afterwards is bookkeeping, so a
    failure there cannot lose or repeat it."""
    status = "approved" if action == "approve" else "rejected"
    if not settle(invoice_id, status, user["email"], was="needs_review", user_id=user["id"], note=note):
        with db.pool().connection() as c, c.transaction():
            if c.execute("update invoices set status='processing' where id=%s and status='needs_review'",
                         (invoice_id,)).rowcount:
                c.execute("update jobs set done=false, attempts=0, locked_until=null, run_after=now() "
                          "where invoice_id=%s", (invoice_id,))
                db.audit(c, invoice_id, "system", "records_changed")
        raise Conflict("Our records changed since this invoice was checked. It is being checked again: "
                       "review the new result.")
    try:
        if graph().get_state(_config(invoice_id)).next == ("wait",):
            graph().invoke(Command(resume=True), _config(invoice_id))
    except Exception:
        log.exception("could not close the workflow for invoice %s", invoice_id)
    return status
