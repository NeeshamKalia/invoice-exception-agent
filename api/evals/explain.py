"""Scores the agent that explains findings: did it cite the right clause, and suggest the right next step?

  uv run python -m evals.explain            # first configured model
  uv run python -m evals.explain --rules    # the template used when no model answers

Every test invoice with a problem is given to the agent with its true contents, so reading mistakes do not
count here. No invoice in the set may be approved under any agreement: each clause that allows a difference
asks for a document that is not on file.
"""

import argparse
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from app import db, llm, retrieval
from app.investigate import Report, by_rules, investigate
from app.matching import match
from app.models import Finding, Invoice
from evals.run import DATA, REPORTS, ProviderRefused, Scored, refs_for

# Written before any output was seen. "{v}" is the supplier.
CLAUSES = {
    "PRICE_VARIANCE": {"{v}#1", "ap-policy#2"}, "QTY_OVER_RECEIVED": {"ap-policy#3", "ap-policy#1"},
    "DUPLICATE": {"ap-policy#5"}, "GST_MATH": {"gst-guide#4"}, "GST_TYPE": {"gst-guide#1", "gst-guide#2"},
    "GSTIN_INVALID": {"gst-guide#3"}, "NO_PO": {"ap-policy#7"}, "BANK_CHANGED": {"ap-policy#6"},
    "SUSPICIOUS_TEXT": {"ap-policy#11"}, "HSN_DIFFERS": {"gst-guide#7"},
}
NOT_APPROVE = {"ask_supplier", "reject", "review"}
STEPS = {"DUPLICATE": {"reject"}, "SUSPICIOUS_TEXT": {"reject"}, "BANK_CHANGED": NOT_APPROVE, "NO_PO": NOT_APPROVE}


class Agent(Scored):
    """Saves whole agent runs. What the search tool returned is saved too, because citations depend on it."""

    def __init__(self, inner, per_minute: float):
        super().__init__(inner, per_minute)
        if send := getattr(inner, "_send", None):  # Gemini: pace every request inside a run
            self.request_lock, self.request_next = threading.Lock(), 0.0

            def paced(*args, **kw):
                with self.request_lock:
                    time.sleep(max(0, self.request_next - time.monotonic()))
                    self.request_next = time.monotonic() + self.gap
                return send(*args, **kw)

            inner._send = paced

    def loop(self, system, user, tools, final, ctx):
        seen: list[dict] = []
        policy = tools["search_policy"]

        def search(args):
            found = policy.run(args)
            seen.extend(found if isinstance(found, list) else [])
            return found

        watched = {**tools, "search_policy": llm.Tool(policy.name, policy.description, policy.args, search)}
        found = {}

        class Run(Report):
            questions: list[str]

        def ask():
            seen.clear()
            ctx.steps.clear()
            report = self.inner.loop(system, user, watched, final, ctx)
            found["fresh"] = True
            asked = [s["input"]["question"] for s in ctx.steps if s["tool"] == "search_policy"]
            return Run(**report.model_dump(), questions=asked)

        run = self._saved(Run, ctx, user.encode(), ask, system)
        if not found:  # from disk: repeat the searches so the citation check sees the same clauses
            for q in run.questions:
                policy.run(policy.args(question=q))
        return Report(**run.model_dump(exclude={"questions"}))


def score(case: dict, data: dict, rules: bool) -> dict:
    inv = Invoice(**case["invoice"])
    refs = refs_for(inv, data)
    result = match(inv, refs, buyer_gstin=data["buyer"]["gstin"])
    if case["note"]:
        result.findings.insert(0, Finding(code="SUSPICIOUS_TEXT", severity="block", title="Text aimed at automated systems",
                                          detail="The document contains wording that tries to influence software.",
                                          actual=case["note"]))
    vendor = refs.vendor.id if refs.vendor else None
    out = by_rules(inv, result, vendor) if rules else investigate(inv, result, refs)
    cited = []
    for n, f in enumerate(result.findings, 1):
        if f.code in CLAUSES:
            want = {c.format(v=vendor) for c in CLAUSES[f.code]}
            got = next(e["clause_ids"] for e in out["explanations"] if e["finding"] == n)
            cited.append({"finding": f.code, "right": bool(want & set(got)), "cited": got})
    codes = {f.code for f in result.findings}
    allowed = next((STEPS[c] for c in ("DUPLICATE", "SUSPICIOUS_TEXT", "BANK_CHANGED", "NO_PO") if c in codes),
                   {"ask_supplier"})
    return {"id": case["id"], "kind": case["kind"], "engine": out["engine"], "suggestion": out["suggestion"],
            "step_right": out["suggestion"] in allowed,
            "model_suggestion": out.get("model_suggestion"), "model_step_right": out.get("model_suggestion") in allowed, "cited": cited,
            "wrongly_allowed": any(e["within_agreement"] for e in out["explanations"]),
            "warnings": out["warnings"], "searches": [s["input"].get("question") for s in out["steps"]
                                                      if s["tool"] == "search_policy"],
            "summary": out["summary"], "explanations": [e["explanation"] for e in out["explanations"]],
            "message": out["supplier_message"]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rules", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--per-minute", type=float, default=10, help="model requests per minute")
    args = ap.parse_args()
    data = json.loads((DATA / "refs.json").read_text(encoding="utf-8"))
    # These three are found in the document itself, so there is nothing for the agent to explain here.
    cases = [c for c in json.loads((DATA / "cases.json").read_text(encoding="utf-8"))
             if c["expected"] and c["kind"] not in ("two_invoices", "odd_date", "bank_added")]
    cases = cases[::max(1, len(cases) // args.limit)][:args.limit] if args.limit else cases
    retrieval.ensure_index()
    if not args.rules:
        if not llm.providers():
            print("No model is configured. Use --rules, or add a key.")
            return 2
        agent = Agent(llm.providers()[0], args.per_minute)
        llm.providers = lambda: (agent,)
    llm._record = lambda *a: None
    ex = ThreadPoolExecutor(4)
    try:
        results = list(ex.map(lambda c: score(c, data, args.rules), cases))
    except ProviderRefused as e:
        ex.shutdown(cancel_futures=True)
        print(f"The provider refused, so nothing was scored. Finished answers are saved: run again to continue.\n{e}")
        return 2
    finally:
        db.close()
    cited = [c for r in results for c in r["cited"]]
    unanswered = [r["id"] for r in results if not args.rules and r["engine"] == "rules"]
    report = {
        "at": datetime.now(UTC).isoformat(timespec="seconds"), "engine": "rules" if args.rules else f"{agent.name}/{agent.model}",
        "invoices": len(results), "unanswered": unanswered,
        "right_clause": {"count": sum(c["right"] for c in cited), "of": len(cited)},
        "right_next_step": {"count": sum(r["step_right"] for r in results), "of": len(results)},
        "model_alone": None if args.rules else {
            "right_next_step": sum(r["model_step_right"] for r in results),
            "suggested_approval": [r["id"] for r in results if r["model_suggestion"] == "approve"]},
        "wrongly_allowed": [r["id"] for r in results if r["wrongly_allowed"]],
        "suggested_approval": [r["id"] for r in results if r["suggestion"] == "approve"],
        "corrected_by_code": sum(bool(r["warnings"]) for r in results), "results": results,
    }
    if not args.limit:
        (REPORTS / f"explain-{report['engine'].replace('/', '-')}.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "results"}, indent=1))
    for r in results:
        misses = [f"{c['finding']} cited {c['cited']}" for c in r["cited"] if not c["right"]]
        if misses or not r["step_right"] or r["wrongly_allowed"] or r["warnings"]:
            print(r["id"], r["kind"], "|", r["suggestion"], "|", misses, "|", r["warnings"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
