"""The model layer with stand-in providers. The main question: what can a hostile or broken model do?"""

import httpx2
import pytest

from app import investigate as inv_mod
from app import llm, retrieval
from app.config import settings
from app.investigate import Explanation, Report, SearchArgs, investigate
from app.matching import match
from app.models import Invoice
from evals.run import refs_for

CLAUSE = {"id": "ap-policy#2", "title": "Policy", "heading": "Rate tolerance", "body": "Two percent.", "score": 0.9}


class Stub:
    model = "stub-1"

    def __init__(self, name, fn):
        self.name, self.loop, self.read = name, fn, fn


@pytest.fixture
def case(data, monkeypatch):
    calls = []
    monkeypatch.setattr(llm, "_record", lambda ctx, p, ok, err, ms: calls.append((p.name, ok, err)))
    monkeypatch.setattr(retrieval, "search", lambda q, v, k=4: [CLAUSE])
    inv = Invoice(**data["cases"]["inv-21"]["invoice"])
    refs = refs_for(inv, data)
    return inv, match(inv, refs, buyer_gstin=data["buyer"]["gstin"]), refs, calls


def use(monkeypatch, *providers):
    monkeypatch.setattr(llm, "providers", lambda: providers)


def report(**kw):
    base = {"summary": "s", "suggestion": "approve", "supplier_message": None, "explanations": [
        Explanation(finding=1, explanation="ok", within_agreement=True, clause_ids=["V99#1"])]}
    return Report(**{**base, **kw})


def test_compromised_model_cannot_get_an_approval_shown(case, monkeypatch):
    inv, result, refs, _ = case
    use(monkeypatch, Stub("a", lambda *a: report()))
    out = investigate(inv, result, refs)
    assert out["suggestion"] == "review"
    assert out["explanations"][0]["clause_ids"] == [] and not out["explanations"][0]["within_agreement"]
    assert len(out["warnings"]) == 2


def test_cited_clause_must_have_been_retrieved(case, monkeypatch):
    inv, result, refs, _ = case

    def loop(system, user, tools, final, ctx):
        tools["search_policy"].run(SearchArgs(question="rate"))
        return report(explanations=[Explanation(finding=1, explanation="ok", within_agreement=True,
                                                clause_ids=["ap-policy#2"])])

    use(monkeypatch, Stub("a", loop))
    out = investigate(inv, result, refs)
    assert out["suggestion"] == "approve" and "ap-policy#2" in out["clauses"]


def test_bank_change_never_produces_a_supplier_message(data, case, monkeypatch):
    inv = Invoice(**data["cases"]["inv-46"]["invoice"])
    refs = refs_for(inv, data)
    use(monkeypatch, Stub("a", lambda *a: report(suggestion="ask_supplier", supplier_message="Please confirm")))
    assert investigate(inv, match(inv, refs, buyer_gstin=data["buyer"]["gstin"]), refs)["supplier_message"] is None


def test_bank_details_are_not_sent(case, monkeypatch):
    inv, result, refs, _ = case
    seen = []
    use(monkeypatch, Stub("a", lambda s, user, *a: seen.append(user) or report()))
    investigate(inv, result, refs)
    assert inv.bank_account not in seen[0] and inv.ifsc not in seen[0]


def test_second_provider_takes_over(case, monkeypatch):
    inv, result, refs, calls = case

    def down(*a):
        raise llm.ModelFailed("stopped: refusal")

    use(monkeypatch, Stub("a", down), Stub("b", lambda *a: report()))
    assert investigate(inv, result, refs)["engine"] == "b/stub-1"
    assert calls == [("a", False, "stopped: refusal"), ("b", True, None)]


def test_all_providers_down_still_gives_a_report(case, monkeypatch):
    inv, result, refs, _ = case

    def down(*a):
        raise llm.ModelFailed("x")

    use(monkeypatch, Stub("a", down))
    out = investigate(inv, result, refs)
    assert out["engine"] == "rules" and "unavailable" in out["warnings"][0]


def test_tools_have_no_argument_naming_a_supplier(case):
    inv, _, refs, _ = case
    for t in inv_mod._tools(inv, refs, "V01", {}, 1).values():
        if t.name != "submit_report":
            assert set(t.args.model_fields) <= {"question"}


def message(content, stop="tool_use"):
    return {"id": "m", "type": "message", "role": "assistant", "model": "claude-opus-5-6", "content": content,
            "stop_reason": stop, "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 5}}


def tool_use(name, args, i="t1"):
    return {"type": "tool_use", "id": i, "name": name, "input": args}


@pytest.fixture
def claude(monkeypatch):
    """The real Anthropic SDK with a fake network, so request shape and parsing are both exercised."""
    import json

    import anthropic

    monkeypatch.setattr(settings(), "anthropic_api_key", "test-key")
    sent, replies = [], []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx2.Response(200, json=replies.pop(0))

    c = llm.Claude()
    c.client = anthropic.Anthropic(api_key="k", max_retries=0,
                                   http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handler)))
    return c, sent, replies


def test_claude_loop_runs_tools_then_returns_the_report(claude, case):
    c, sent, replies = claude
    inv, _, refs, _ = case
    ctx, seen = llm.Ctx("investigate", "investigate_v1"), {}
    replies += [message([tool_use("search_policy", {"question": "rate"}), tool_use("nope", {}, "t2")]),
                message([tool_use("submit_report", report().model_dump())])]
    out = c.loop("sys", "user", inv_mod._tools(inv, refs, "V01", seen, 1), "submit_report", ctx)
    assert out.summary == "s" and "ap-policy#2" in seen and ctx.usage.total == 30
    results = sent[1]["messages"][2]["content"]
    assert [r["is_error"] for r in results] == [False, True]
    assert sent[1]["messages"][:1] == sent[0]["messages"]  # history only grows
    assert all(t["strict"] and t["input_schema"]["additionalProperties"] is False for t in sent[0]["tools"])


@pytest.mark.parametrize("stop", ["refusal", "max_tokens", "end_turn", "schema_enforcement_failed"])
def test_claude_tool_calls_are_ignored_on_other_stops(claude, case, stop):
    c, _, replies = claude
    inv, _, refs, _ = case
    replies.append(message([tool_use("submit_report", report().model_dump())], stop))
    with pytest.raises(llm.ModelFailed):
        c.loop("s", "u", inv_mod._tools(inv, refs, "V01", {}, 1), "submit_report", llm.Ctx("i", "v"))


def test_claude_loop_stops_at_the_step_limit(claude, case):
    c, sent, replies = claude
    inv, _, refs, _ = case
    replies += [message([tool_use("search_policy", {"question": "again"})])] * 20
    with pytest.raises(llm.ModelFailed, match="step limit"):
        c.loop("s", "u", inv_mod._tools(inv, refs, "V01", {}, 1), "submit_report", llm.Ctx("i", "v"))
    assert len(sent) == settings().agent_max_steps


def test_claude_reads_a_document_and_invented_values_are_caught(claude, data, monkeypatch):
    import json

    from app.config import ROOT
    from app.extraction import extract

    c, sent, replies = claude
    truth = data["cases"]["inv-01"]["invoice"]
    monkeypatch.setattr(llm, "providers", lambda: (c,))
    monkeypatch.setattr(llm, "_record", lambda *a: None)
    draft = {**truth, "total": "99999.00", "other_text": None}
    replies.append(message([{"type": "text", "text": json.dumps(draft)}], "end_turn"))
    inv, findings, engine = extract((ROOT / "data/invoices/inv-01.pdf").read_bytes())
    assert engine == "anthropic/claude-opus-5-6" and [f.title for f in findings] == ["Could not confirm the total"]
    assert sent[0]["output_config"]["format"]["type"] == "json_schema"
    assert sent[0]["messages"][0]["content"][0]["type"] == "document"
