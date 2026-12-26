"""Scores four search methods on the same questions. The cut-off is chosen on `dev`, reported on `test`."""

import json
from pathlib import Path

from app import retrieval as r

QUESTIONS = Path(__file__).resolve().parent.parent / "data" / "retrieval.json"


def score(ranked: dict[int, list[str]], qs: list[dict]) -> dict:
    hit1 = hit3 = mrr = 0.0
    for i, item in enumerate(qs):
        pos = next((n for n, c in enumerate(ranked[i]) if c in item["gold"]), None)
        hit1 += pos == 0
        hit3 += pos is not None and pos < 3
        mrr += 0 if pos is None else 1 / (pos + 1)
    n = len(qs)
    return {"n": n, "hit@1": round(hit1 / n, 3), "hit@3": round(hit3 / n, 3), "mrr": round(mrr / n, 3)}


def run() -> dict:
    r.ensure_index()
    qs = json.loads(QUESTIONS.read_text(encoding="utf-8"))
    vec = [r.vector_search(x["q"], x["vendor"]) for x in qs]
    key = [r.keyword_search(x["q"], x["vendor"]) for x in qs]
    hyb = [r.fuse(a, b) for a, b in zip(vec, key, strict=True)]
    rer = [r.rerank(x["q"], h[:12]) for x, h in zip(qs, hyb, strict=True)]
    live = [r.search(x["q"], x["vendor"]) for x in qs]  # exactly what the agent calls, cut-off included
    out = {"dev": {}, "test": {}}
    for split in out:
        idx = [i for i, x in enumerate(qs) if x["split"] == split and x["gold"]]
        for name, res in {"in use": live, "vector": vec, "keyword": key, "hybrid": hyb, "hybrid + rerank": rer}.items():
            out[split][name] = score({n: [c["id"] for c in res[i]] for n, i in enumerate(idx)}, [qs[i] for i in idx])

    def refusal(top, split, cut):
        yes = [t for t, x in zip(top, qs, strict=True) if x["split"] == split and x["gold"]]
        no = [t for t, x in zip(top, qs, strict=True) if x["split"] == split and not x["gold"]]
        return {"answerable kept": round(sum(t >= cut for t in yes) / len(yes), 3),
                "unanswerable refused": round(sum(t < cut for t in no) / len(no), 3)}

    out["cut_off"] = {}
    for name, res in {"vector": vec, "hybrid + rerank": rer}.items():
        top = [x[0]["score"] if x else -99.0 for x in res]
        # Strictest cut-off that loses no answerable dev question: a missing clause is worse than a weak one.
        best = min(t for t, x in zip(top, qs, strict=True) if x["split"] == "dev" and x["gold"])
        out["cut_off"][name] = {"best_on_dev": round(best, 3), "dev": refusal(top, "dev", best),
                                "test": refusal(top, "test", best)}
    top = [x[0]["score"] for x in vec]
    out["cut_off"]["in_use"] = {"method": "vector", "value": r.MIN_SCORE,
                                "test": refusal(top, "test", r.MIN_SCORE)}
    return out


if __name__ == "__main__":
    print(json.dumps(run(), indent=1))
