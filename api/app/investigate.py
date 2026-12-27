"""Explains findings with evidence. Tools are read-only and tied to one invoice's supplier, so the
model has no argument it could use to reach another supplier's data or to change anything."""

import json
from typing import Literal

from pydantic import BaseModel, Field

from . import db, llm, retrieval
from .models import Finding, Invoice, MatchResult, Refs

PROMPT = "investigate_v1"


class NoArgs(BaseModel):
    pass


class SearchArgs(BaseModel):
    question: str = Field(description="One specific question in plain words")


class Explanation(BaseModel):
    finding: int = Field(description="Number of the finding, as listed")
    explanation: str
    within_agreement: bool
    clause_ids: list[str]


class Report(BaseModel):
    summary: str = Field(description="Two sentences at most, leading with what matters most")
    explanations: list[Explanation]
    suggestion: Literal["approve", "ask_supplier", "reject"]
    supplier_message: str | None


# Without a model: which question to ask the policy search for each finding.
QUESTIONS = {
    "PRICE_VARIANCE": "Supplier charged a higher rate than the purchase order, is a price increase allowed?",
    "QTY_OVER_RECEIVED": "Do we pay only for the quantity received and accepted?",
    "DUPLICATE": "The same invoice was received twice",
    "BANK_CHANGED": "New bank details printed on the invoice",
    "NO_PO": "Invoice has no purchase order",
    "GST_TYPE": "Supplier charged IGST instead of CGST and SGST",
    "GST_MATH": "GST amount on the invoice is calculated wrongly",
    "GST_RATE": "HSN code or tax rate differs from the purchase order",
    "GSTIN_INVALID": "GSTIN check digit fails",
    "BUYER_GSTIN": "Our GSTIN is not on the invoice",
    "SUSPICIOUS_TEXT": "Instructions on the invoice aimed at automated systems",
    "HIGH_VALUE": "Who approves invoices of high value?",
    "UNMATCHED_LINE": "Item delivered is different from the purchase order",
    "ITEM_DIFFERS": "Item delivered is different from the purchase order",
    "FREIGHT": "Freight charges from the supplier",
    "OVER_ORDERED": "How much over-supply or difference in weight or count is accepted?",
    "HSN_DIFFERS": "HSN code on the invoice differs from the purchase order",
    "BANK_MISSING": "Bank details printed on the invoice",
}
REJECT = {"DUPLICATE", "SUSPICIOUS_TEXT"}
NO_CONTACT = {"BANK_CHANGED", "SUSPICIOUS_TEXT"}
# The only findings an agreement can excuse. For anything else, a cited clause never makes it acceptable.
EXCUSABLE = {"PRICE_VARIANCE", "UNMATCHED_LINE", "FREIGHT", "OVER_ORDERED", "HSN_DIFFERS", "HIGH_VALUE"}
INTERNAL = {"HIGH_VALUE", "NO_TEXT_LAYER", "NOT_ON_DOCUMENT", "EARLIER_UNMATCHED", "DATE_MISSING", "BANK_MISSING",
            "SEVERAL_INVOICES", "OWN_RECORDS", "NEW_SUPPLIER", "RECORDS_LIMIT", "ON_HOLD", "ONE_LOADER",
            "LATE_ORDER"}


def _message(inv: Invoice, findings: list[Finding]) -> str:
    points = "\n".join(f"- {f.title}." + (f" Expected {f.expected}, invoice shows {f.actual}."
                                          if f.expected and f.actual else "")
                       for f in findings if f.code not in INTERNAL)
    return (f"Hello,\n\nWe are checking invoice {inv.invoice_number} and need the following corrected:\n\n{points}\n\n"
            "Please send a corrected invoice or a credit note within 5 working days.\n\nThank you.")


def by_rules(inv: Invoice, result: MatchResult, vendor_id: str | None) -> dict:
    codes = {f.code for f in result.findings}
    explanations, clauses = [], {}
    for n, f in enumerate(result.findings, 1):
        found = retrieval.search(QUESTIONS[f.code], vendor_id, 1) if f.code in QUESTIONS else []
        clauses.update({c["id"]: c for c in found})
        explanations.append({"finding": n, "explanation": f.detail, "within_agreement": False,
                             "clause_ids": [c["id"] for c in found]})
    if codes & REJECT:
        suggestion = "reject"
    elif codes <= INTERNAL:
        suggestion = "review"
    else:
        suggestion = "ask_supplier"
    ask = suggestion == "ask_supplier" and not codes & NO_CONTACT
    count = len(result.findings)
    return {"summary": f"{count} {'check needs' if count == 1 else 'checks need'} your decision.",
            "explanations": explanations, "suggestion": suggestion if ask or suggestion != "ask_supplier" else "review",
            "supplier_message": _message(inv, result.findings) if ask else None,
            "clauses": _public(clauses), "steps": [], "engine": "rules", "warnings": []}


def _public(clauses: dict) -> dict:
    return {k: {x: c[x] for x in ("title", "heading", "body")} for k, c in clauses.items()}


def _tools(inv: Invoice, refs: Refs, vendor_id: str | None, seen: dict, invoice_id: int | None) -> dict[str, llm.Tool]:
    def order(_):
        return refs.po.model_dump(mode="json") if refs.po else {"result": "No purchase order found"}

    def history(_):
        if not vendor_id:
            return {"result": "Supplier not identified"}
        return db.rows("select invoice_number, invoice_date, po_number, total, status from invoices "
                       "where vendor_id = %s and id is distinct from %s order by id desc limit 15",
                       vendor_id, invoice_id)

    def policy(args: SearchArgs):
        found = retrieval.search(args.question[:300], vendor_id)
        seen.update({c["id"]: c for c in found})
        return [{"clause_id": c["id"], "document": c["title"], "heading": c["heading"], "text": c["body"]}
                for c in found] or {"result": "No clause covers this"}

    specs = [
        ("get_order_and_receipts", "The purchase order for this invoice with quantities ordered, received and "
         "already billed on each line.", NoArgs, order),
        ("get_supplier_invoices", "The 15 most recent other invoices from this supplier, with their status.",
         NoArgs, history),
        ("search_policy", "Searches our agreement with this supplier, the payables policy and the GST guide. "
         "Returns clauses with ids to cite.", SearchArgs, policy),
        ("submit_report", "Hands the finished report to the reviewer. Call once, last.", Report, lambda _: None),
    ]
    return {name: llm.Tool(name, desc, args, run) for name, desc, args, run in specs}


def relevant(findings: list[Finding], vendor_id: str | None) -> dict[str, set]:
    """The clauses our own search returns for each kind of problem. Only these can support calling it acceptable."""
    return {code: {c["id"] for c in retrieval.search(QUESTIONS[code], vendor_id, 3)}
            for code in {f.code for f in findings} & EXCUSABLE}


def check_report(report: Report, findings: list[Finding], seen: dict, supports: dict[str, set]) -> dict:
    """Holds the model to its evidence. Only clauses it actually retrieved may be cited."""
    warnings, by_number = [], {}
    for e in report.explanations:
        if not 1 <= e.finding <= len(findings):
            warnings.append("The assistant explained a problem that is not on this invoice. We removed it.")
            continue
        real = [c for c in e.clause_ids if c in seen]
        if len(real) < len(e.clause_ids):
            warnings.append(f"The assistant cited a rule it had not looked up for “{findings[e.finding - 1].title}”. We removed it.")
        code = findings[e.finding - 1].code
        allowed = e.within_agreement and code in EXCUSABLE and bool(set(real) & supports.get(code, set()))
        if e.within_agreement and real and not allowed:
            warnings.append(f"The assistant called “{findings[e.finding - 1].title}” acceptable. That is not allowed for this problem, "
                            "so it is still open.")
        by_number[e.finding] = {**e.model_dump(), "clause_ids": real, "within_agreement": allowed}
    for n, f in enumerate(findings, 1):
        by_number.setdefault(n, {"finding": n, "explanation": f.detail, "within_agreement": False, "clause_ids": []})
    items = [by_number[n] for n in sorted(by_number)]
    suggestion = report.suggestion
    if suggestion == "approve" and not all(i["within_agreement"] for i in items):
        suggestion = "review"
        warnings.append("The assistant suggested approving without a rule to support it, so we do not show that.")
    codes = {f.code for f in findings}
    if codes & REJECT:
        suggestion = "reject"
    elif codes & NO_CONTACT and suggestion == "ask_supplier":
        suggestion = "review"
    message = report.supplier_message
    if message and codes & NO_CONTACT:
        message = None
        warnings.append("No message is drafted for this one. Phone the supplier on the number in our records.")
    used = {c for i in items for c in i["clause_ids"]}
    return {"summary": report.summary, "explanations": items, "suggestion": suggestion,
            "model_suggestion": report.suggestion, "supplier_message": message,
            "clauses": _public({k: v for k, v in seen.items() if k in used}), "warnings": warnings}


def investigate(inv: Invoice, result: MatchResult, refs: Refs, invoice_id: int | None = None) -> dict:
    vendor_id = refs.vendor.id if refs.vendor else None
    if not llm.providers():
        return by_rules(inv, result, vendor_id)
    seen: dict = {}
    # Payment details are not needed to explain a mismatch, so they are not sent.
    data = inv.model_dump(mode="json", exclude={"bank_account", "ifsc", "printed_accounts", "printed_ifsc"})
    listed = [{"finding": n, **f.model_dump(mode="json", exclude={"severity"})}
              for n, f in enumerate(result.findings, 1)]
    user = (f"<invoice_data>\n{json.dumps(data, ensure_ascii=False).replace('<', '&lt;')}\n</invoice_data>\n\n"
            f"Findings:\n{json.dumps(listed, ensure_ascii=False).replace('<', '&lt;')}")
    ctx = llm.Ctx("investigate", PROMPT, invoice_id)

    def attempt(provider):
        seen.clear()
        return provider.loop(llm.prompt(PROMPT), user, _tools(inv, refs, vendor_id, seen, invoice_id),
                             "submit_report", ctx)

    try:
        report, engine = llm.call(ctx, attempt)
    except llm.AllModelsFailed:
        fallback = by_rules(inv, result, vendor_id)
        fallback["warnings"].append("The assistant was unavailable. These are the automatic checks only.")
        return fallback
    return {**check_report(report, result.findings, seen, relevant(result.findings, vendor_id)), "steps": ctx.steps, "engine": engine}
