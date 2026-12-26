"""Scores the pipeline on the 56 synthetic invoices and the search questions.

  uv run python -m evals.run            # score, print, write evals/reports/latest.json
  uv run python -m evals.run --gate     # also exit 1 if a limit is broken (used in CI)

With a model credential, the first configured model reads every invoice. That can cost money, and free
tiers have a daily limit. Answers are kept in evals/.cache, so a stopped run continues where it ended.
LLM_MODE=rules never calls a model.
"""

import argparse
import hashlib
import json
import math
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from app import extraction, llm
from app.extraction import PROMPT, Unreadable, extract
from app.matching import match, norm_number
from app.models import Invoice, PastInvoice, PurchaseOrder, Refs, Vendor
from evals import retrieval

DATA = Path(__file__).resolve().parent.parent / "data"
REPORTS = Path(__file__).with_name("reports")
DOCUMENT_CODES = {"UNREADABLE", "NO_TEXT_LAYER", "BANK_MISSING"}  # say "a person must look", not "this is wrong"
FIELDS = [f for f in Invoice.model_fields if f != "lines" and not f.startswith("printed_")]


class ProviderRefused(Exception):
    """The provider refuses to go on: quota used up, outage, wrong key or unknown model. Not caught by the pipeline, so rules never fill in for a model."""


class Scored:
    """The first configured model, paced, with answers saved to disk. No fallback: a score belongs to one model."""

    def __init__(self, inner, per_minute: float):
        self.inner, self.name, self.model = inner, inner.name, inner.model
        self.free = getattr(inner, "free", False)
        self.gap, self.next, self.lock = 60 / per_minute, 0.0, threading.Lock()

    def read(self, system, pdf, schema, ctx):
        return self._saved(schema, ctx, pdf, lambda: self.inner.read(system, pdf, schema, ctx), system)

    def pace(self):
        with self.lock:
            time.sleep(max(0, self.next - time.monotonic()))
            self.next = time.monotonic() + self.gap

    def _saved(self, schema, ctx, content: bytes, ask, system):
        key = hashlib.sha256(system.encode() + json.dumps(schema.model_json_schema()).encode() + content).hexdigest()
        path = Path(__file__).with_name(".cache") / self.model / f"{key}.json"
        if path.exists():
            saved = json.loads(path.read_text(encoding="utf-8"))
            ctx.usage = llm.Usage(**saved["usage"])
            return schema.model_validate(saved["answer"])
        for wait in (30, 60, None):
            self.pace()
            try:
                ctx.usage = llm.Usage()
                answer = ask()
                break
            except Exception as e:
                status = getattr(e, "status_code", None)
                outage = status == 429 or (status or 0) >= 500 or "imeout" in str(e) or "APIConnection" in str(e)
                # Outages and bad keys say nothing about how well the model reads, so they are never scored.
                if status in (400, 401, 403, 404) or (outage and wait is None):
                    raise ProviderRefused(str(e)[:300]) from e
                if not outage:
                    raise
                time.sleep(wait)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"answer": answer.model_dump(mode="json"), "usage": vars(ctx.usage)}), encoding="utf-8")
        return answer


def model_only(text):
    raise Unreadable("the model gave no usable answer")


def wilson_upper(k: int, n: int, z: float = 1.96) -> float:
    if not n:
        return 1.0
    p = k / n
    return (p + z * z / (2 * n) + z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / (1 + z * z / n)


def refs_for(inv: Invoice, data: dict) -> Refs:
    vendor = next((v for v in data["vendors"] if v["gstin"] == inv.vendor_gstin), None)
    po = next((p for p in data["purchase_orders"] if p["number"] == inv.po_number), None)
    owner = next((v for v in data["vendors"] if po and v["id"] == po["vendor_id"]), None)
    return Refs(vendor=Vendor(**vendor) if vendor else None, po=PurchaseOrder(**po) if po else None,
                po_vendor=Vendor(**owner) if owner else None,
                history=[PastInvoice(**h) for h in data["history"] if vendor and h["vendor_id"] == vendor["id"]])


def score_case(case: dict, data: dict) -> dict:
    truth = Invoice(**case["invoice"])
    pdf = (DATA / "invoices" / f"{case['id']}.pdf").read_bytes()
    try:
        inv, findings, engine = extract(pdf)
    except (Unreadable, llm.AllModelsFailed) as e:
        return {**case, "read": False, "codes": ["UNREADABLE"], "fields": {}, "error": str(e), "engine": "none"}
    found = findings + match(inv, refs_for(inv, data), buyer_gstin=data["buyer"]["gstin"]).findings
    fields = {f: getattr(inv, f) == getattr(truth, f) for f in FIELDS}
    key = [(x.qty, x.unit_price, x.amount, x.gst_rate, norm_number(x.description)) for x in inv.lines]
    fields["lines"] = key == [(x.qty, x.unit_price, x.amount, x.gst_rate, norm_number(x.description)) for x in truth.lines]
    return {**case, "read": True, "codes": sorted({f.code for f in found}), "fields": fields, "engine": engine}


def summarise(results: list[dict]) -> dict:
    bad = [r for r in results if r["expected"]]
    good = [r for r in results if not r["expected"]]
    readable = [r for r in bad if r["read"]]  # an unread document could not have cleared, so it proves nothing
    false_clears = [r["id"] for r in readable if not r["codes"]]
    needless = [r["id"] for r in good if r["codes"]]
    tp, fp, fn = Counter(), Counter(), Counter()
    for r in results:
        if not r["read"]:
            continue
        got, want = set(r["codes"]) - DOCUMENT_CODES, set(r["expected"])
        tp.update(got & want)
        fp.update(got - want)
        fn.update(want - got)
    by_layout = defaultdict(lambda: {"documents": 0, "read": 0, "fields_right": 0, "fields": 0})
    for r in results:
        row = by_layout[r["layout"]]
        row["documents"] += 1
        row["read"] += r["read"]
        row["fields_right"] += sum(r["fields"].values())
        row["fields"] += len(FIELDS) + 1  # an unread document scores zero, it is not left out
    fields = sum(x["fields"] for x in by_layout.values())
    return {
        "invoices": len(results), "with_problems": len(bad),
        "false_clears": {"count": len(false_clears), "of": len(readable), "unread": len(bad) - len(readable), "ids": false_clears,
                         "upper_95": round(wilson_upper(len(false_clears), len(readable)), 3)},
        "needless_reviews": {"count": len(needless), "of": len(good), "ids": needless},
        "field_accuracy": round(sum(x["fields_right"] for x in by_layout.values()) / fields, 3),
        "by_layout": dict(by_layout),
        "findings": {c: {"found": tp[c], "missed": fn[c], "wrong": fp[c]} for c in sorted(tp | fp | fn)},
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--gate", action="store_true")
    ap.add_argument("--limit", type=int, default=0, help="score only the first N invoices")
    ap.add_argument("--per-minute", type=float, default=5, help="model requests per minute")
    args = ap.parse_args()
    data = json.loads((DATA / "refs.json").read_text(encoding="utf-8"))
    cases = json.loads((DATA / "cases.json").read_text(encoding="utf-8"))
    cases = cases[:args.limit] if args.limit else cases
    costs: list[Decimal] = []
    if chain := llm.providers():
        scored = Scored(chain[0], args.per_minute)
        llm.providers = lambda: (scored,)
        extraction.read_with_rules = model_only
        llm._record = lambda ctx, p, ok, err, ms: costs.append(llm.cost(p, ctx.usage) or Decimal(0))
    ex = ThreadPoolExecutor(6)
    try:
        results = list(ex.map(lambda c: score_case(c, data), cases))
    except ProviderRefused as e:
        ex.shutdown(cancel_futures=True)
        print(f"The provider refused, so nothing was scored. Finished answers are saved. If this is a limit or an outage, run "
              f"this again later to continue.\n{e}")
        return 2
    engines = Counter(r["engine"] for r in results)
    report = {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "reader": next((e for e, _ in engines.most_common() if e != "none"), "none"), "engines": dict(engines),
        "prompt": PROMPT if llm.providers() else None,
        "cost_usd": str(sum(costs)) if costs else None,
        "pipeline": summarise(results), "search": retrieval.run(),
        "cases": [{k: r[k] for k in ("id", "kind", "layout", "expected", "codes", "engine")} for r in results],
    }
    REPORTS.mkdir(exist_ok=True)
    text = json.dumps(report, indent=1)
    if not args.limit:
        (REPORTS / "latest.json").write_text(text, encoding="utf-8")
        name = "rules" if not llm.providers() else report["reader"].replace("/", "-")
        (REPORTS / f"{name}.json").write_text(text, encoding="utf-8")
    p, s = report["pipeline"], report["search"]
    print(json.dumps(p, indent=1))
    print(json.dumps({"reader": report["reader"], "search_test": s["test"], "cut_off": s["cut_off"]["in_use"]}, indent=1))
    problems = []
    if p["false_clears"]["count"]:
        problems.append(f"cleared invoices with problems: {p['false_clears']['ids']}")
    if missed := {c: x for c, x in p["findings"].items() if x["missed"]}:
        problems.append(f"missed findings: {missed}")
    if p["field_accuracy"] < 0.85:
        problems.append(f"field accuracy {p['field_accuracy']} is under 0.85")
    if s["test"]["in use"]["hit@3"] < 0.9:
        problems.append("search hit@3 is under 0.9")
    for x in problems:
        print("LIMIT BROKEN:", x)
    return 1 if args.gate and problems else 0


if __name__ == "__main__":
    sys.exit(main())
