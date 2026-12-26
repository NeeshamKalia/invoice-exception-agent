"""Search over supplier agreements and policy.

`search` uses plain vector similarity. Keyword, hybrid and reranked search are kept because
evals/retrieval.py compares all four: on this corpus the extra steps did not improve results."""

import re
from functools import lru_cache
from pathlib import Path

import numpy as np

from . import db
from .config import ROOT, settings

POLICIES = ROOT / "data" / "policies"
EMBED_MODEL = "BAAI/bge-small-en-v1.5"
RERANK_MODEL = "Xenova/ms-marco-MiniLM-L-6-v2"
# Below this similarity we say "nothing found". Chosen on the dev questions only (evals/retrieval.py).
MIN_SCORE = 0.595


@lru_cache
def _embedder():
    from fastembed import TextEmbedding

    return TextEmbedding(EMBED_MODEL, cache_dir=settings().model_cache)


@lru_cache
def _reranker():
    from fastembed.rerank.cross_encoder import TextCrossEncoder

    return TextCrossEncoder(RERANK_MODEL, cache_dir=settings().model_cache)


def load_chunks(folder: Path = POLICIES) -> list[dict]:
    """One chunk per numbered clause, so a citation always points at a whole clause."""
    out = []
    for path in sorted(folder.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        title = text.split("\n", 1)[0].lstrip("# ").strip()
        for m in re.finditer(r"^## (\d+)\. (.+)\n([\s\S]*?)(?=^## |\Z)", text, re.M):
            out.append({"id": f"{path.stem}#{m[1]}", "doc": path.stem, "title": title,
                        "heading": m[2].strip(), "body": m[3].strip(),
                        "vendor_id": path.stem if re.fullmatch(r"V\d+", path.stem) else None})
    return out


def index() -> int:
    chunks = load_chunks()
    vectors = list(_embedder().embed([f"{c['title']}. {c['heading']}. {c['body']}" for c in chunks]))
    with db.pool().connection() as conn, conn.transaction():
        conn.execute("delete from chunks")
        for c, v in zip(chunks, vectors, strict=True):
            conn.execute(
                "insert into chunks (id, doc, title, heading, body, vendor_id, embedding) "
                "values (%(id)s, %(doc)s, %(title)s, %(heading)s, %(body)s, %(vendor_id)s, %(v)s)",
                {**c, "v": np.asarray(v)})
    return len(chunks)


def ensure_index() -> None:
    """Re-indexes only when the documents on disk differ from what is stored."""
    stored = {(r["id"], r["heading"], r["body"]) for r in db.rows("select id, heading, body from chunks")}
    if stored != {(c["id"], c["heading"], c["body"]) for c in load_chunks()}:
        index()


COLS = "id, title, heading, body"
SCOPE = "(vendor_id is null or vendor_id = %(vendor)s)"  # never another supplier's agreement


def vector_search(query: str, vendor: str | None, k: int = 20) -> list[dict]:
    v = np.asarray(next(iter(_embedder().query_embed(query))))
    with db.pool().connection() as c:
        return c.execute(
            f"select {COLS}, 1 - (embedding <=> %(v)s) as score from chunks where {SCOPE} "  # noqa: S608 - constants only
            "order by embedding <=> %(v)s limit %(k)s", {"v": v, "vendor": vendor, "k": k}).fetchall()


def keyword_search(query: str, vendor: str | None, k: int = 20) -> list[dict]:
    words = re.findall(r"[a-zA-Z]{3,}", query.lower())
    if not words:
        return []
    with db.pool().connection() as c:
        return c.execute(
            f"select {COLS} from chunks, to_tsquery('english', %(q)s) t "  # noqa: S608
            f"where tsv @@ t and {SCOPE} order by ts_rank_cd(tsv, t) desc, id limit %(k)s",
            {"q": " | ".join(words), "vendor": vendor, "k": k}).fetchall()


def fuse(*lists: list[dict], k: int = 60) -> list[dict]:
    """Reciprocal rank fusion."""
    score: dict[str, float] = {}
    item = {}
    for found in lists:
        for rank, row in enumerate(found):
            score[row["id"]] = score.get(row["id"], 0) + 1 / (k + rank + 1)
            item[row["id"]] = row
    return [item[i] for i in sorted(score, key=lambda i: -score[i])]


def rerank(query: str, found: list[dict]) -> list[dict]:
    if not found:
        return []
    scores = _reranker().rerank(query, [f"{r['heading']}. {r['body']}" for r in found])
    ranked = [{**r, "score": float(s)} for r, s in zip(found, scores, strict=True)]
    return sorted(ranked, key=lambda r: -r["score"])


def search(query: str, vendor: str | None, k: int = 4) -> list[dict]:
    return [r for r in vector_search(query, vendor, k) if r["score"] >= MIN_SCORE]
