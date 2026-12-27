"""The real Gemini SDK against a local stand-in server, so requests and parsing are both exercised."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from google.genai import types

from app import llm
from app.config import ROOT, Settings, settings
from app.extraction import Draft, extract
from app.investigate import NoArgs, Report, SearchArgs, check_report
from app.models import Finding
from evals.run import ProviderRefused, Scored

REPORT = {"summary": "s", "suggestion": "ask_supplier", "supplier_message": None, "explanations": []}
USAGE = {"total_input_tokens": 100, "total_cached_tokens": 40, "total_output_tokens": 10, "total_thought_tokens": 5,
         "total_tokens": 115}


@pytest.fixture
def server(monkeypatch):
    sent, replies = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            sent.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
            code, body = replies.pop(0)
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *a):
            pass

    http = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    real = types.HttpOptions
    monkeypatch.setattr(llm.gemini_types, "HttpOptions",
                        lambda **kw: real(base_url=f"http://127.0.0.1:{http.server_port}", **kw))
    monkeypatch.setattr(settings(), "gemini_api_key", "test-key")
    monkeypatch.setattr(llm, "_record", lambda *a: None)
    yield sent, replies
    http.shutdown()


def reply(status, *steps):
    return 200, {"id": "i", "object": "interaction", "status": status, "steps": list(steps), "usage": USAGE,
                 "model": "gemini-3.8-flash"}


def call(name, args, i="c1"):
    return {"type": "function_call", "id": i, "name": name, "arguments": args}


def text(value):
    return {"type": "model_output", "content": [{"type": "text", "text": value}]}


BUSY = (429, {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED"}})


def tools():
    return {"look": llm.Tool("look", "Looks", NoArgs, lambda _: {"ok": 1}),
            "search": llm.Tool("search", "Searches", SearchArgs, lambda a: [a.question]),
            "submit_report": llm.Tool("submit_report", "Ends", Report, lambda _: None)}


def test_loop_returns_history_unchanged_and_answers_every_call(server):
    sent, replies = server
    thought = {"type": "thought", "signature": "c2lnbmF0dXJl"}
    replies += [reply("requires_action", thought, call("search", {"question": "rate"}), call("nope", {}, "c2")),
                reply("requires_action", call("submit_report", REPORT))]
    ctx = llm.Ctx("investigate", "v")
    assert llm.Gemini("gemini-3.8-flash").loop("sys", "user", tools(), "submit_report", ctx).summary == "s"
    second = sent[1]["input"]
    assert second[0] == sent[0]["input"][0] and second[1]["signature"] == thought["signature"]
    results = [x for x in second if x["type"] == "function_result"]
    assert [(r["call_id"], r["is_error"]) for r in results] == [("c1", False), ("c2", True)]
    assert sent[0]["store"] is False and sent[0]["system_instruction"] == "sys"
    assert vars(ctx.usage) == {"input": 120, "output": 30, "cache_read": 80, "cache_write": 0}


@pytest.mark.parametrize("status", ["incomplete", "failed", "budget_exceeded"])
def test_unfinished_answers_are_not_used(server, status):
    server[1].append(reply(status, call("submit_report", REPORT)))
    with pytest.raises(llm.ModelFailed):
        llm.Gemini("m").loop("s", "u", tools(), "submit_report", llm.Ctx("i", "v"))


def test_busy_model_hands_over_to_the_other_free_one(server, data, monkeypatch):
    sent, replies = server
    monkeypatch.setattr(llm, "providers", lambda: (llm.Gemini("gemini-3.8-flash"), llm.Gemini("gemini-3.5-flash-lite")))
    truth = {**data["cases"]["inv-01"]["invoice"], "other_text": None}
    replies += [BUSY, reply("completed", text(json.dumps(truth)))]
    _, findings, engine = extract((ROOT / "data/invoices/inv-01.pdf").read_bytes())
    assert engine == "gemini/gemini-3.5-flash-lite" and findings == []
    assert [s["model"] for s in sent] == ["gemini-3.8-flash", "gemini-3.5-flash-lite"]
    assert sent[1]["input"][0]["content"][0]["mime_type"] == "application/pdf"
    assert set(sent[1]["response_format"]["schema"]["required"]) == set(Draft.model_fields)


def test_eval_stops_at_the_limit_and_keeps_answers(server, data, monkeypatch, tmp_path):
    import evals.run as run

    sent, replies = server
    monkeypatch.setattr(run, "__file__", str(tmp_path / "run.py"))
    monkeypatch.setattr(run.time, "sleep", lambda s: None)
    scored = Scored(llm.Gemini("gemini-3.8-flash"), 1000)
    draft = json.dumps({**data["cases"]["inv-01"]["invoice"], "other_text": None})
    replies += [reply("completed", text(draft)), BUSY, BUSY, BUSY]
    first = scored.read("sys", b"one", Draft, llm.Ctx("e", "v"))
    assert scored.read("sys", b"one", Draft, llm.Ctx("e", "v")) == first and len(sent) == 1
    with pytest.raises(ProviderRefused):
        scored.read("sys", b"two", Draft, llm.Ctx("e", "v"))


def test_free_tier_is_refused_in_production(monkeypatch):
    from app import config

    ok = {"app_env": "production", "app_secret": "x" * 40, "database_url": "postgresql://x", "gemini_api_key": "k"}
    monkeypatch.setattr(config, "Settings", lambda: Settings(**ok, _env_file=None))
    with pytest.raises(RuntimeError, match="paid Gemini"):
        config.settings.__wrapped__()


@pytest.mark.parametrize("code, shown", [
    ("BANK_CHANGED", "review"), ("DUPLICATE", "reject"), ("SUSPICIOUS_TEXT", "reject"),
    ("QTY_OVER_RECEIVED", "review"), ("PRICE_VARIANCE", "approve")])
def test_a_clause_cannot_excuse_fraud_or_undelivered_goods(code, shown):
    """Seen in a real run: the model cited the bank details clause correctly, then suggested approval."""
    finding = Finding(code=code, severity="block", title="t", detail="d")
    report = Report(summary="s", suggestion="approve", supplier_message=None, explanations=[
        {"finding": 1, "explanation": "e", "within_agreement": True, "clause_ids": ["ap-policy#6"]}])
    clause = {"title": "t", "heading": "h", "body": "b"}
    out = check_report(report, [finding], {"ap-policy#6": clause}, {finding.code: {"ap-policy#6"}})
    assert out["suggestion"] == shown and out["model_suggestion"] == "approve"
    assert out["explanations"][0]["within_agreement"] is (shown == "approve")
