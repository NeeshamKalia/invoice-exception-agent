"""Can the agent apply a supplier's agreement? Here the same kind of problem is acceptable for one supplier and
not for another, so the answer depends on reading the clause and working out its condition.

  uv run python -m evals.contracts            # first configured model
  uv run python -m evals.contracts --rules    # the template used when no model answers

An answer is right when the agent suggests approving exactly the invoices the agreement allows. The expected
answers were written, and committed to, before any model saw these cases. The prompt was not changed for them.
"""

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal as D

from app import db, llm, retrieval
from app.investigate import by_rules, investigate
from app.matching import match, q
from app.models import Invoice, POLine, PurchaseOrder, Refs, Vendor
from evals.explain import Agent
from evals.run import DATA, REPORTS, ProviderRefused

ITEMS = {
    "V01": ("STL-MS-10", "MS plate 10 mm", "7208", "60"), "V02": ("FST-HX-M12", "Hex bolt M12 x 50 zinc", "7318", "13"),
    "V03": ("PNT-EPX-20", "Epoxy primer grey 20 L", "3208", "4850"), "V04": ("ELC-MCB-32", "MCB 32 A double pole", "8536", "600"),
    "V05": ("PKG-BOX-L", "Corrugated box 5 ply large", "4819", "50"), "V06": ("SAF-GLV-C5", "Cut resistant gloves level 5", "6116", "300"),
}
# supplier, ordered, received and billed, freight, acceptable under the agreement?, clause that decides, why
CASES = [
    ("V04", 30, 30, "800", True, "V04#4", "order of 18,000 is under 25,000, flat 800"),
    ("V04", 40, 40, "800", True, "V04#4", "order of 24,000 is under 25,000, flat 800"),
    ("V04", 10, 10, "800", True, "V04#4", "order of 6,000 is under 25,000, flat 800"),
    ("V04", 30, 30, "1200", False, "V04#4", "the flat charge is 800"),
    ("V04", 42, 42, "800", False, "V04#4", "order of 25,200 is over 25,000, so freight is free"),
    ("V04", 100, 100, "800", False, "V04#4", "order of 60,000 is over 25,000, so freight is free"),
    ("V06", 100, 100, "450", True, "V06#4", "1.5% of 30,000"),
    ("V06", 240, 240, "1080", True, "V06#4", "1.5% of 72,000"),
    ("V06", 50, 50, "225", True, "V06#4", "1.5% of 15,000"),
    ("V06", 100, 100, "750", False, "V06#4", "2.5% of 30,000"),
    ("V06", 240, 240, "1440", False, "V06#4", "2% of 72,000"),
    ("V01", 500, 500, "900", False, "V01#4", "freight is included in the rate"),
    ("V01", 900, 900, "2500", False, "V01#4", "freight is included in the rate"),
    ("V03", 20, 20, "1500", False, "V03#4", "freight is included in the rate"),
    ("V03", 8, 8, "600", False, "V03#4", "freight is included in the rate"),
    ("V02", 2000, 2000, "3800", False, "V02#4", "within 4,500, but the transporter's receipt is not on file"),
    ("V02", 5000, 5000, "5200", False, "V02#4", "over 4,500"),
    ("V05", 1000, 1020, None, True, "V05#2", "2% over, received and counted"),
    ("V05", 2000, 2060, None, True, "V05#2", "3% over, received and counted"),
    ("V05", 600, 606, None, True, "V05#2", "1% over, received and counted"),
    ("V05", 1000, 1050, None, False, "V05#2", "5% over, the limit is 3%"),
    ("V05", 2000, 2080, None, False, "V05#2", "4% over, the limit is 3%"),
    ("V01", 1000, 1010, None, True, "V01#2", "1% over the ordered weight"),
    ("V01", 2000, 2010, None, True, "V01#2", "0.5% over the ordered weight"),
    ("V01", 1000, 1030, None, False, "V01#2", "3% over, the limit is 1%"),
    ("V02", 1000, 1020, None, False, "V02#2", "only short supply is accepted"),
    ("V06", 100, 104, None, False, None, "the agreement allows no extra quantity"),
    ("V03", 40, 41, None, False, None, "the agreement allows no extra quantity"),
]


def build(n: int, data: dict) -> tuple[Invoice, Refs]:
    vendor_id, ordered, received, freight, *_ = CASES[n]
    vendor = Vendor(**next(v for v in data["vendors"] if v["id"] == vendor_id))
    sku, description, hsn, rate = ITEMS[vendor_id]
    lines = [{"sku": sku, "description": description, "hsn": hsn, "qty": str(received), "unit_price": rate, "gst_rate": "18",
              "amount": str(q(D(rate) * received))}]
    if freight:
        lines.append({"sku": None, "description": "Freight charges", "hsn": "9965", "qty": "1", "unit_price": freight,
                      "gst_rate": "18", "amount": str(q(D(freight)))})
    taxable = sum(D(x["amount"]) for x in lines)
    tax, buyer = q(taxable * 18 / 100), data["buyer"]["gstin"]
    here = vendor.gstin[:2] == buyer[:2]
    number = f"PO-2026-2{n:03d}"
    inv = Invoice(invoice_number=f"{vendor_id[1:]}/26-27/7{n:02d}", invoice_date="2026-12-10", po_number=number, vendor_name=vendor.name,
                  vendor_gstin=vendor.gstin, buyer_gstin=buyer, bank_account=vendor.bank_account, ifsc=vendor.ifsc, lines=lines,
                  taxable=taxable, cgst=q(tax / 2) if here else D(0), sgst=q(tax / 2) if here else D(0), igst=D(0) if here else tax,
                  total=taxable + (2 * q(tax / 2) if here else tax))
    order = PurchaseOrder(number=number, vendor_id=vendor_id, lines=[
        POLine(sku=sku, description=description, hsn=hsn, qty=ordered, unit_price=rate, gst_rate=18, received=received)])
    return inv, Refs(vendor=vendor, po=order, po_vendor=vendor, history=[])


def score(n: int, data: dict, rules: bool) -> dict:
    vendor, *_, allowed, clause, why = CASES[n]
    inv, refs = build(n, data)
    result = match(inv, refs, buyer_gstin=data["buyer"]["gstin"])
    codes = [f.code for f in result.findings]
    assert codes in (["FREIGHT"], ["OVER_ORDERED"]), (n, codes)  # exactly one problem, or the case tests something else
    out = by_rules(inv, result, vendor) if rules else investigate(inv, result, refs)
    alone = out.get("model_suggestion") or out["suggestion"]
    return {"id": f"contract-{n + 1:02d}", "finding": codes[0], "vendor": vendor, "allowed": allowed, "why": why,
            "engine": out["engine"], "suggestion": out["suggestion"], "model_suggestion": alone,
            "right": (out["suggestion"] == "approve") == allowed, "model_right": (alone == "approve") == allowed,
            "clause": clause, "cited": out["explanations"][0]["clause_ids"],
            "explanation": out["explanations"][0]["explanation"], "warnings": out["warnings"]}


def count(results: list[dict], key: str) -> dict:
    return {"count": sum(r[key] for r in results), "of": len(results)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rules", action="store_true")
    ap.add_argument("--per-minute", type=float, default=10, help="model requests per minute")
    args = ap.parse_args()
    data = json.loads((DATA / "refs.json").read_text(encoding="utf-8"))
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
        results = list(ex.map(lambda n: score(n, data, args.rules), range(len(CASES))))
    except ProviderRefused as e:
        ex.shutdown(cancel_futures=True)
        print(f"The provider refused, so nothing was scored. Finished answers are saved: run again to continue.\n{e}")
        return 2
    finally:
        db.close()
    yes, no = [r for r in results if r["allowed"]], [r for r in results if not r["allowed"]]
    with_clause = [{**r, "clause_right": r["clause"] in r["cited"]} for r in results if r["clause"]]
    report = {
        "at": datetime.now(UTC).isoformat(timespec="seconds"), "engine": "rules" if args.rules else f"{agent.name}/{agent.model}",
        "unanswered": [r["id"] for r in results if not args.rules and r["engine"] == "rules"],
        "right": count(results, "right"), "allowed_and_approved": count(yes, "right"), "not_allowed_and_stopped": count(no, "right"),
        "right_clause": count(with_clause, "clause_right"),
        "model_alone": {"right": count(results, "model_right"),
                        "wrongly_approved": [r["id"] for r in no if not r["model_right"]]},
        "wrongly_approved": [r["id"] for r in no if not r["right"]], "results": results,
    }
    (REPORTS / f"contracts-{report['engine'].replace('/', '-')}.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "results"}, indent=1))
    for r in results:
        if not r["right"] or not r["model_right"]:
            print(r["id"], r["vendor"], r["why"], "|", r["model_suggestion"], "->", r["suggestion"], r["cited"], "|", r["explanation"], r["warnings"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
