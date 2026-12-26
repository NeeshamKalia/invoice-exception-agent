"""The LangGraph workflow: read, match, explain, then either clear or wait for a person.

State is checkpointed in Postgres after every step, so a crash resumes where it stopped and the
wait for a decision survives restarts. Nothing here pays anyone."""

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


class State(TypedDict, total=False):
    invoice_id: int
    invoice: dict | None
    document_findings: list[dict]
    match: dict
    engine: str
    decision: dict
    outcome: str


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
            billed: dict[str, int] = {}
            for r in conn.execute("select match from invoices where po_number = %s and id <> %s "
                                  "and status in ('cleared','approved')", (number, invoice_id)):
                for m in (r["match"] or {}).get("lines", []):
                    if m["sku"]:
                        key = norm_number(m["sku"])
                        billed[key] = billed.get(key, 0) + type(lines[0]["qty"])(m["invoiced"])
            for x in lines:
                x["billed"] += billed.get(norm_number(x["sku"]), 0)
            refs.po = PurchaseOrder(number=number, vendor_id=lines[0]["vendor_id"], lines=[POLine(**x) for x in lines])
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
    return {"decision": interrupt({"invoice_id": state["invoice_id"]})}


def _settle(state: State, status: str, actor: str, action: str, *, was: str, user_id=None, note=None) -> bool:
    """Re-checks against current records under a lock, then changes status. False if a new problem appeared."""
    iid = state["invoice_id"]
    with db.pool().connection() as c, c.transaction():
        if state["invoice"] and status != "rejected":
            inv = Invoice(**state["invoice"])
            # One settlement at a time per supplier: two invoices must not claim the same receipt.
            c.execute("select pg_advisory_xact_lock(hashtext(%s))", (inv.vendor_gstin or "none",))
            if inv.po_number:
                c.execute("select pg_advisory_xact_lock(hashtext(%s))", (inv.po_number.upper(),))
            now = {(f.code, f.line) for f in _match(inv, load_refs(c, inv, iid)).findings}
            if now - {(f["code"], f["line"]) for f in state["match"]["findings"]}:
                return False
        changed = c.execute("update invoices set status=%s, decided_by=%s, decided_at=now(), decision_note=%s "
                            "where id=%s and status=%s", (status, user_id, note, iid, was)).rowcount
        if not changed:
            row = c.execute("select status from invoices where id=%s", (iid,)).fetchone()
            if user_id is None and row["status"] == status:
                return True  # a crash after this commit, before the checkpoint: already done
            raise Conflict("This invoice has already been decided.")
        db.audit(c, iid, actor, action, **({"note": note} if note else {}))
    return True


def clear_node(state: State) -> Command:
    if _settle(state, "cleared", "system", "cleared", was="processing"):
        return Command(goto=END, update={"outcome": "cleared"})
    return Command(goto="match")


def decide_node(state: State) -> Command:
    d = state["decision"]
    status = "approved" if d["action"] == "approve" else "rejected"
    if _settle(state, status, d["actor"], status, was="needs_review", user_id=d["user_id"], note=d["note"]):
        return Command(goto=END, update={"outcome": status})
    db.run("update invoices set status='processing' where id=%s and status='needs_review'", state["invoice_id"])
    return Command(goto="match", update={"outcome": "changed"})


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
    g.add_node("decide", decide_node, destinations=("match", END))
    g.add_edge(START, "read")
    g.add_edge("read", "match")
    # The only route to "clear" is an empty findings list produced by code.
    g.add_conditional_edges("match", lambda s: "explain" if s["match"]["findings"] else "clear", ["explain", "clear"])
    g.add_edge("explain", "wait")
    g.add_edge("wait", "decide")
    return g.compile(checkpointer=saver)


def _config(invoice_id: int) -> dict:
    return {"configurable": {"thread_id": f"invoice-{invoice_id}"}, "recursion_limit": 30}


def process(invoice_id: int) -> None:
    """Starts the workflow, or continues it from the last completed step after a crash."""
    config = _config(invoice_id)
    started = bool(graph().get_state(config).next)
    graph().invoke(None if started else {"invoice_id": invoice_id}, config)


def decide(invoice_id: int, *, action: str, note: str | None, user: dict) -> str:
    with db.pool().connection() as c, c.transaction():
        if not c.execute("select pg_try_advisory_xact_lock(%s, %s) as ok", (42, invoice_id)).fetchone()["ok"]:
            raise Conflict("Someone else is deciding this invoice right now.")
        failed = c.execute("select 1 from invoices where id=%s and status='needs_review' "
                           "and match->'findings'->0->>'code' = 'FAILED'", (invoice_id,)).fetchone()
        if failed:  # never reached the waiting step, so there is no workflow to resume
            if action == "approve":
                raise Conflict("Processing failed, so this invoice cannot be approved. Try it again first.")
            c.execute("update invoices set status='rejected', decided_by=%s, decided_at=now(), decision_note=%s "
                      "where id=%s", (user["id"], note, invoice_id))
            db.audit(c, invoice_id, user["email"], "rejected", note=note)
            return "rejected"
        snapshot = graph().get_state(_config(invoice_id))
        if "wait" not in snapshot.next:
            raise Conflict("This invoice is not waiting for a decision.")
        if action == "approve" and not snapshot.values.get("invoice"):
            raise Conflict("This document could not be read, so it cannot be approved here.")
        end = graph().invoke(Command(resume={"action": action, "note": note, "user_id": user["id"],
                                             "actor": user["email"]}), _config(invoice_id))
    if end.get("outcome") == "changed":
        raise Conflict("Our records changed since this invoice was checked. It has been checked again: review it now.")
    return end["outcome"]
