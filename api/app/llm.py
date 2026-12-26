"""Model access: Claude, Gemini and OpenAI, whichever are configured, tried in that order, and a
typed failure that sends the invoice to a person. Each provider supports two shapes: read a document,
and run a tool loop."""

import base64
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

import anthropic
import openai
from google import genai
from google.genai import types as gemini_types
from pydantic import BaseModel, ValidationError

from . import db
from .config import settings
from .safety import mask, mask_data

log = logging.getLogger("llm")
PROMPTS = Path(__file__).with_name("prompts")
MAX_OUTPUT = 16_000
# USD per million tokens: input, output, cache read. Models not listed are recorded without a cost.
PRICES = {
    "claude-opus-5-6": ("4", "20", "0.20"),
    "claude-sonnet-5-6": ("2", "10", "0.10"),
    "claude-haiku-5-5": ("0.10", "0.50", None),
    "gemini-3.8-flash": ("1.50", "7.50", "0.15"),  # from 1 January 2027; half this before then
}
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class ModelFailed(Exception):
    """This provider could not give a usable answer. The next one is tried."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class AllModelsFailed(Exception):
    pass


@dataclass
class Tool:
    name: str
    description: str
    args: type[BaseModel]
    run: Callable[[Any], Any]


@dataclass
class Usage:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0

    @property
    def total(self) -> int:
        return self.input + self.output + self.cache_read + self.cache_write


@dataclass
class Ctx:
    purpose: str
    prompt_version: str
    invoice_id: int | None = None
    usage: Usage = field(default_factory=Usage)
    steps: list[dict] = field(default_factory=list)


@lru_cache
def prompt(version: str) -> str:
    return (PROMPTS / f"{version}.md").read_text(encoding="utf-8")


def strict_schema(model: type[BaseModel]) -> dict:
    """All keys required and no extras, which both providers need for exact tool arguments."""
    schema = anthropic.transform_schema(model)

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                node["required"] = list(node.get("properties", {}))
                node["additionalProperties"] = False
            node.pop("default", None)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(schema)
    return schema


def run_tool(tools: dict[str, Tool], name: str, raw: Any, ctx: Ctx) -> tuple[str, bool]:
    """Validates arguments, runs a tool and returns (text, is_error). Errors go back to the model."""
    tool = tools.get(name)
    if not tool:
        return f"There is no tool called {name}.", True
    try:
        args = tool.args.model_validate(raw)
    except ValidationError as e:
        return f"Invalid arguments: {e.errors(include_url=False, include_input=False)}", True
    result = tool.run(args)
    ctx.steps.append({"tool": name, "input": mask_data(args.model_dump(mode="json"))})
    return json.dumps(result, ensure_ascii=False, default=str), False


def _within_limits(ctx: Ctx, started: float) -> None:
    s = settings()
    if ctx.usage.total > s.agent_max_tokens_per_invoice:
        raise ModelFailed("token limit for one invoice reached")
    if time.monotonic() - started > s.agent_max_seconds:
        raise ModelFailed("time limit for one invoice reached")


class Claude:
    name = "anthropic"

    def __init__(self):
        s = settings()
        self.model = s.anthropic_model
        kw = {"api_key": s.anthropic_api_key} if s.anthropic_api_key else {}
        self.client = anthropic.Anthropic(timeout=s.llm_timeout_s, max_retries=1, **kw)

    def _common(self, system: str) -> dict:
        return {
            "model": self.model, "max_tokens": MAX_OUTPUT, "betas": [FALLBACK_BETA],
            "fallbacks": "default", "cache_control": {"type": "ephemeral"}, "system": system,
            "output_config": {"effort": settings().anthropic_effort},
        }

    @staticmethod
    def _count(ctx: Ctx, u) -> None:
        ctx.usage.input += u.input_tokens
        ctx.usage.output += u.output_tokens
        ctx.usage.cache_read += u.cache_read_input_tokens or 0
        ctx.usage.cache_write += u.cache_creation_input_tokens or 0

    def read(self, system: str, pdf: bytes, schema: type[BaseModel], ctx: Ctx) -> BaseModel:
        res = self.client.beta.messages.parse(
            **self._common(system), output_format=schema,
            messages=[{"role": "user", "content": [
                {"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                                "data": base64.b64encode(pdf).decode()}},
                {"type": "text", "text": "Return the contents of this invoice."}]}])
        self._count(ctx, res.usage)
        if res.stop_reason != "end_turn" or res.parsed_output is None:
            raise ModelFailed(f"stopped: {res.stop_reason}")
        return res.parsed_output

    def loop(self, system: str, user: str, tools: dict[str, Tool], final: str, ctx: Ctx) -> BaseModel:
        s = settings()
        specs = [{"name": t.name, "description": t.description, "strict": True,
                  "input_schema": strict_schema(t.args)} for t in tools.values()]
        messages: list = [{"role": "user", "content": user}]
        started = time.monotonic()
        for _ in range(s.agent_max_steps):
            _within_limits(ctx, started)
            res = self.client.beta.messages.create(**self._common(system), tools=specs, messages=messages)
            self._count(ctx, res.usage)
            if res.stop_reason != "tool_use":
                raise ModelFailed(f"stopped without a report: {res.stop_reason}")
            messages.append({"role": "assistant", "content": res.content})  # append-only history
            results = []
            for block in res.content:
                if block.type != "tool_use":
                    continue
                if block.name == final:
                    try:
                        return tools[final].args.model_validate(block.input)
                    except ValidationError as e:
                        raise ModelFailed("report did not match the schema") from e
                text, is_error = run_tool(tools, block.name, block.input, ctx)
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": text,
                                "is_error": is_error})
            messages.append({"role": "user", "content": results})
        raise ModelFailed("step limit reached")


class Gemini:
    """Uses the Interactions API without server-side storage, so each request carries the full history."""

    name = "gemini"

    def __init__(self, model: str):
        s = settings()
        self.model, self.free = model, not s.gemini_paid
        self.client = genai.Client(api_key=s.gemini_api_key, http_options=gemini_types.HttpOptions(
            timeout=int(s.llm_timeout_s * 1000), retry_options=gemini_types.HttpRetryOptions(attempts=1)))

    def _send(self, system: str, steps: list, ctx: Ctx, **kw):
        try:
            res = self.client.interactions.create(
                model=self.model, system_instruction=system, input=steps, store=False,
                generation_config={"max_output_tokens": MAX_OUTPUT}, **kw)
        except Exception as e:
            # This API raises its own error family, separate from google.genai.errors and not exported.
            raise ModelFailed(f"{type(e).__name__}: {e}", getattr(e, "status_code", None)) from e
        if u := res.usage:
            cached, prompt_tokens = u.total_cached_tokens or 0, u.total_input_tokens or 0
            ctx.usage.input += max(prompt_tokens - cached, 0)
            ctx.usage.cache_read += cached
            # Everything that is not input is billed as output, thinking included.
            ctx.usage.output += max((u.total_tokens or 0) - prompt_tokens, u.total_output_tokens or 0)
        return res

    def read(self, system: str, pdf: bytes, schema: type[BaseModel], ctx: Ctx) -> BaseModel:
        res = self._send(system, [{"type": "user_input", "content": [
            {"type": "document", "data": base64.b64encode(pdf).decode(), "mime_type": "application/pdf"},
            {"type": "text", "text": "Return the contents of this invoice."}]}], ctx,
            response_format={"type": "text", "mime_type": "application/json", "schema": strict_schema(schema)})
        if res.status != "completed" or not res.output_text:
            raise ModelFailed(f"stopped: {res.status}")
        return schema.model_validate_json(res.output_text)

    def loop(self, system: str, user: str, tools: dict[str, Tool], final: str, ctx: Ctx) -> BaseModel:
        specs = [{"type": "function", "name": t.name, "description": t.description,
                  "parameters": strict_schema(t.args)} for t in tools.values()]
        steps: list = [{"type": "user_input", "content": [{"type": "text", "text": user}]}]
        started = time.monotonic()
        for _ in range(settings().agent_max_steps):
            _within_limits(ctx, started)
            res = self._send(system, steps, ctx, tools=specs)
            calls = [x for x in res.steps or [] if x.type == "function_call"]
            if res.status not in ("requires_action", "completed") or not calls:
                raise ModelFailed(f"stopped without a report: {res.status}")
            steps += res.steps  # as received: thought signatures must come back unchanged
            for call in calls:
                if call.name == final:
                    try:
                        return tools[final].args.model_validate(call.arguments)
                    except ValidationError as e:
                        raise ModelFailed("report did not match the schema") from e
                text, is_error = run_tool(tools, call.name, call.arguments, ctx)
                steps.append({"type": "function_result", "name": call.name, "call_id": call.id,
                              "is_error": is_error, "result": [{"type": "text", "text": text}]})
        raise ModelFailed("step limit reached")


class OpenAI:
    name = "openai"

    def __init__(self):
        s = settings()
        self.model = s.openai_model
        self.client = openai.OpenAI(api_key=s.openai_api_key, timeout=s.llm_timeout_s, max_retries=1)

    @staticmethod
    def _count(ctx: Ctx, u) -> None:
        if u:
            cached = u.input_tokens_details.cached_tokens if u.input_tokens_details else 0
            ctx.usage.input += u.input_tokens - cached
            ctx.usage.cache_read += cached
            ctx.usage.output += u.output_tokens

    def read(self, system: str, pdf: bytes, schema: type[BaseModel], ctx: Ctx) -> BaseModel:
        data = "data:application/pdf;base64," + base64.b64encode(pdf).decode()
        res = self.client.responses.parse(
            model=self.model, instructions=system, text_format=schema, store=False,
            max_output_tokens=MAX_OUTPUT,
            input=[{"role": "user", "content": [
                {"type": "input_file", "filename": "invoice.pdf", "file_data": data},
                {"type": "input_text", "text": "Return the contents of this invoice."}]}])
        self._count(ctx, res.usage)
        if res.status != "completed" or res.output_parsed is None:
            raise ModelFailed(f"stopped: {res.status}")
        return res.output_parsed

    def loop(self, system: str, user: str, tools: dict[str, Tool], final: str, ctx: Ctx) -> BaseModel:
        s = settings()
        specs = [{"type": "function", "name": t.name, "description": t.description, "strict": True,
                  "parameters": strict_schema(t.args)} for t in tools.values()]
        items: list = [{"role": "user", "content": user}]
        started = time.monotonic()
        for _ in range(s.agent_max_steps):
            _within_limits(ctx, started)
            res = self.client.responses.create(
                model=self.model, instructions=system, tools=specs, input=items, store=False,
                include=["reasoning.encrypted_content"], max_output_tokens=MAX_OUTPUT)
            self._count(ctx, res.usage)
            calls = [o for o in res.output if o.type == "function_call"]
            if res.status != "completed" or not calls:
                raise ModelFailed(f"stopped without a report: {res.status}")
            items += res.output
            for call in calls:
                try:
                    raw = json.loads(call.arguments)
                except json.JSONDecodeError as e:
                    raise ModelFailed("tool arguments were not JSON") from e
                if call.name == final:
                    try:
                        return tools[final].args.model_validate(raw)
                    except ValidationError as e:
                        raise ModelFailed("report did not match the schema") from e
                text, _ = run_tool(tools, call.name, raw, ctx)
                items.append({"type": "function_call_output", "call_id": call.call_id, "output": text})
        raise ModelFailed("step limit reached")


def _has_claude() -> bool:
    if settings().anthropic_api_key:
        return True
    try:  # an environment token or an `ant auth login` profile
        c = anthropic.Anthropic()
        return bool(c.api_key or c.auth_token or getattr(c, "credentials", None))
    except Exception:
        return False


@lru_cache
def providers() -> tuple:
    s = settings()
    if s.llm_mode == "rules":
        return ()
    chain = []
    if _has_claude():
        chain.append(Claude())
    if s.gemini_api_key:
        chain += [Gemini(m) for m in dict.fromkeys((s.gemini_model, s.gemini_fallback_model)) if m]
    if s.openai_api_key and s.openai_model:
        chain.append(OpenAI())
    if s.llm_mode == "live" and not chain:
        raise RuntimeError("LLM_MODE=live but no model credential is set")
    return tuple(chain)


def cost(provider, u: Usage) -> Decimal | None:
    if getattr(provider, "free", False):
        return Decimal(0)
    price = PRICES.get(provider.model)
    if not price:
        return None
    i, o, c = (Decimal(x) if x else Decimal(price[0]) for x in price)
    return (u.input * i + u.cache_write * i * Decimal("1.25") + u.cache_read * c + u.output * o) / 1_000_000


def _record(ctx: Ctx, provider, ok: bool, error: str | None, ms: int) -> None:
    u = ctx.usage
    try:
        db.run("insert into llm_calls (invoice_id, purpose, provider, model, prompt_version, ok, error, "
               "input_tokens, output_tokens, cache_read_tokens, cost_usd, latency_ms) "
               "values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
               ctx.invoice_id, ctx.purpose, provider.name, provider.model, ctx.prompt_version, ok,
               mask(error)[:500] if error else None, u.input + u.cache_write, u.output, u.cache_read,
               cost(provider, u), ms)
    except Exception:
        log.exception("could not record a model call")


@lru_cache
def _langfuse():
    s = settings()
    if not (s.langfuse_public_key and s.langfuse_secret_key):
        return None
    from langfuse import Langfuse

    return Langfuse(public_key=s.langfuse_public_key, secret_key=s.langfuse_secret_key,
                    mask=lambda *, data, **_: mask_data(data))


def call(ctx: Ctx, fn: Callable[[Any], BaseModel]) -> tuple[BaseModel, str]:
    """Runs `fn` against each provider in turn. Returns the answer and who gave it."""
    errors = []
    for provider in providers():
        ctx.usage, ctx.steps = Usage(), []
        started, error, answer = time.monotonic(), None, None
        try:
            answer = fn(provider)
        except ModelFailed as e:
            error = str(e)
        except (anthropic.APIError, openai.APIError, ValueError) as e:
            error = f"{type(e).__name__}: {e}"
        ms = int((time.monotonic() - started) * 1000)
        _record(ctx, provider, error is None, error, ms)
        if lf := _langfuse():
            with lf.start_as_current_observation(
                    name=ctx.purpose, as_type="generation", model=provider.model,
                    metadata={"invoice_id": ctx.invoice_id, "prompt": ctx.prompt_version, "ms": ms,
                              "steps": ctx.steps}) as span:
                span.update(output=answer.model_dump(mode="json") if answer else {"error": error},
                            usage_details={"input": ctx.usage.input, "output": ctx.usage.output,
                                           "cache_read_input_tokens": ctx.usage.cache_read})
        if answer is not None:
            return answer, f"{provider.name}/{provider.model}"
        log.warning("%s failed for %s: %s", provider.name, ctx.purpose, mask(error or ""))
        errors.append(f"{provider.name}: {error}")
    raise AllModelsFailed("; ".join(errors) or "no model configured")
