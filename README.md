# Milaan: an invoice exception agent

Milaan reads supplier invoices, compares each one with its purchase order and goods receipt, and clears it if everything agrees. If something is wrong, it gathers the evidence, cites the contract or policy clause that applies, drafts a message to the supplier and waits for a person to decide.

It is built for Indian GST invoices. All companies and documents in this repository are made up.

![An invoice with a price mismatch and a prompt injection attempt](docs/images/review.png)

## The rule the design rests on

**Code finds the problems. The model explains them. The model cannot clear an invoice.**

An invoice clears only when deterministic checks return no findings. The model that explains findings has no way to remove one. The model that reads the PDF is not trusted either: amounts, quantities, rates, tax ids and bank details are checked against the document's own text by code, and scans, which have no text to check, always go to a person. [`tests/test_llm.py`](api/tests/test_llm.py) and [`tests/test_regressions.py`](api/tests/test_regressions.py) run the system with a model that lies or leaves things out.

## How it works

```mermaid
flowchart LR
  U[PDF upload] --> Q[(Postgres queue)]
  Q --> R[Read<br/>Claude, Gemini or OpenAI,<br/>then fixed rules]
  R --> M[Match<br/>order, receipt, GST,<br/>duplicates, bank details]
  M -- no findings --> C[Re-check under lock,<br/>then clear]
  M -- findings --> E[Explain<br/>tool-using agent + clause search]
  E --> W[Wait for a person]
  W --> D[Re-check under lock,<br/>then record decision]
```

| Part | Choice | Why |
|---|---|---|
| Workflow | LangGraph, checkpointed in Postgres | A crash resumes at the last step, so paid model calls are not repeated. A decision can wait for days. |
| Model access | Official SDKs behind one small interface | Structured output, strict tools, prompt caching, a limit on steps and tokens per invoice, and fallback from one model to the next |
| Search | pgvector with local embeddings | Hybrid search and reranking were built and measured. They did not help here, so they are not used. |
| Queue | Postgres `SKIP LOCKED` | One less service to run |
| Web | Next.js, TypeScript | Reviewer sees the evidence next to the document |

More in [docs/architecture.md](docs/architecture.md) and [docs/security.md](docs/security.md).

## Results

From `uv run python -m evals.run`. The full output is in [`api/evals/reports`](api/evals/reports).

**Matching, 56 synthetic invoices, fixed-rules reader (no model)**

| Measure | Result |
|---|---|
| Readable invoices with a problem that were cleared | 0 of 32 (95% upper bound: 11%) |
| Correct invoices sent to a person anyway | 5 of 20 |
| Values read correctly from text PDFs | 697 of 700 |
| Scans read | 0 of 6, all handed to a person |

The rules reader was written for these layouts and the same author wrote the test invoices. These numbers show the checks work and guard against regressions. **They do not predict accuracy on real invoices.** An independent review found five kinds of bad invoice that an earlier version cleared while this table already said zero. Those are now part of the test set. Results with a model are not published yet: run the evals with a key to produce them.

**Search, 24 held-out questions**

| Method | Right clause first | In top 3 |
|---|---|---|
| **Vector with cut-off (in use)** | 79% | 92% |
| Vector | 79% | 100% |
| Keyword | 33% | 63% |
| Hybrid | 75% | 96% |
| Hybrid + rerank | 75% | 88% |

One question is about 4 points. Reranking led slightly on the 10 development questions and trailed on these 24, so the data does not separate the top methods and the simplest was kept. The cut-off was set on the development questions. It costs 2 correct answers in 24 and refuses all 5 off-topic questions.

## Run it

Needs [uv](https://docs.astral.sh/uv/), Node 22 and pnpm. There is no database to install: development uses an embedded Postgres.

```bash
cd api && uv sync && uv run uvicorn app.main:app --port 8100
cd web && pnpm install && pnpm dev      # http://localhost:3100
```

Sign in as `approver@example.com` or `clerk@example.com` with `demo-only-password`. Sixteen sample invoices are processed on first start.

It runs without a model. To have invoices read and explained by one, copy `api/.env.example` to `api/.env` and add a key.

**Gemini, free tier:** create a key at [aistudio.google.com/apikey](https://aistudio.google.com/apikey) and set `GEMINI_API_KEY`. Gemini 3.8 Flash is used first and 3.5 Flash-Lite takes over when it is busy or out of quota. Google may use free tier content to improve its products, so send made-up invoices only. Production refuses to start with a free key.

**Claude:**

```bash
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
```

Claude Opus 5.6 is the default and needs 30-day data retention on the account. Set `ANTHROPIC_MODEL` to change it. `OPENAI_API_KEY` and `OPENAI_MODEL` together add OpenAI. Whatever is configured is tried in the order Claude, Gemini, OpenAI. See [`api/.env.example`](api/.env.example).

With Docker: `docker compose up --build`.

## Test it

```bash
cd api
uv run pytest
LLM_MODE=rules uv run python -m evals.run     # no model
uv run python -m evals.run --limit 5          # first configured model, 5 invoices
uv run python -m evals.run                    # all 56, paced at 5 a minute. Can cost money on a paid key.
```

A model run saves each answer, so if a daily limit stops it, the next run continues from there. The score belongs to one model: fallbacks are switched off.

CI runs the tests and the evals on every change, and fails if an invoice with a known problem is ever cleared.

## Known limits

- No real supplier invoices have been tested, and no model has been scored yet.
- An item described differently from the order is sent to a person, even when it is the same thing.
- A document that cannot be read has to be handled outside the system. There is no form for typing it in.
- Orders, receipts and suppliers come from seed data. There is no ERP import.
- The AWS configuration in [`infra`](infra) validates but has never been applied.
