# Milaan: an invoice exception agent

Milaan reads supplier invoices, compares each one with its purchase order and goods receipt, and clears it if everything agrees. If something is wrong, it gathers the evidence, cites the contract or policy clause that applies, drafts a message to the supplier and waits for a person to decide.

It is built for Indian GST invoices. All companies and documents in this repository are made up.

![An invoice with a price mismatch and a prompt injection attempt](docs/images/review.png)

## The rule the design rests on

**Code finds the problems. The model explains them. The model cannot clear an invoice.**

An invoice clears only when deterministic checks return no findings. Model output can add findings but never remove one, so a prompt injection that fully succeeds still cannot get an invoice approved. [`tests/test_llm.py`](api/tests/test_llm.py) runs the system with a model that has been taken over, to hold that line.

## How it works

```mermaid
flowchart LR
  U[PDF upload] --> Q[(Postgres queue)]
  Q --> R[Read<br/>Claude, second provider,<br/>then fixed rules]
  R --> M[Match<br/>order, receipt, GST,<br/>duplicates, bank details]
  M -- no findings --> C[Re-check under lock,<br/>then clear]
  M -- findings --> E[Explain<br/>tool-using agent + clause search]
  E --> W[Wait for a person]
  W --> D[Re-check under lock,<br/>then record decision]
```

| Part | Choice | Why |
|---|---|---|
| Workflow | LangGraph, checkpointed in Postgres | A crash resumes at the last step, so paid model calls are not repeated. A decision can wait for days. |
| Model access | Official SDKs behind one small interface | Structured output, strict tools, prompt caching, a limit on steps and tokens per invoice, and fallback to a second provider |
| Search | pgvector with local embeddings | Hybrid search and reranking were built and measured. They did not help here, so they are not used. |
| Queue | Postgres `SKIP LOCKED` | One less service to run |
| Web | Next.js, TypeScript | Reviewer sees the evidence next to the document |

More in [docs/architecture.md](docs/architecture.md) and [docs/security.md](docs/security.md).

## Results

From `uv run python -m evals.run`. The full output is in [`api/evals/reports`](api/evals/reports).

**Matching, 50 synthetic invoices, fixed-rules reader (no model)**

| Measure | Result |
|---|---|
| Invoices with a problem that were cleared | 0 of 30 (95% upper bound: 11%) |
| Correct invoices sent to a person anyway | 5 of 20 |
| Text PDFs read correctly | 44 of 44 |
| Scans read | 0 of 6, all handed to a person |

The rules reader was written for these layouts and the same author wrote the test invoices. These numbers show the checks work and guard against regressions. **They do not predict accuracy on real invoices.** Results with a model are not published yet: run the evals with a key to produce them.

**Search, 24 held-out questions**

| Method | Right clause first | In top 3 |
|---|---|---|
| **Vector (in use)** | 79% | 100% |
| Keyword | 33% | 63% |
| Hybrid | 75% | 96% |
| Hybrid + rerank | 75% | 88% |

One question is about 4 points, so the top three methods are close. The simplest was kept. Its "nothing found" cut-off was chosen on a separate set and refuses 5 of 5 off-topic questions while keeping 96% of real ones.

## Run it

Needs [uv](https://docs.astral.sh/uv/), Node 22 and pnpm. There is no database to install: development uses an embedded Postgres.

```bash
cd api && uv sync && uv run uvicorn app.main:app --port 8100
cd web && pnpm install && pnpm dev      # http://localhost:3100
```

Sign in as `approver@example.com` or `clerk@example.com` with `demo-only-password`. Sixteen sample invoices are processed on first start.

It runs without a model. To have invoices read and explained by one:

```bash
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
```

Claude Opus 5.6 is the default and needs 30-day data retention on the account. Set `ANTHROPIC_MODEL` to change it. `OPENAI_API_KEY` and `OPENAI_MODEL` together enable the second provider. See [`api/.env.example`](api/.env.example).

With Docker: `docker compose up --build`.

## Test it

```bash
cd api
uv run pytest
uv run python -m evals.run --gate             # with a credential this calls the model 50 times and costs money
LLM_MODE=rules uv run python -m evals.run     # always free
```

CI runs the tests and the evals on every change, and fails if an invoice with a known problem is ever cleared.

## Known limits

- No real supplier invoices have been tested.
- An item described differently from the order is sent to a person, even when it is the same thing.
- A document that cannot be read has to be handled outside the system. There is no form for typing it in.
- Orders, receipts and suppliers come from seed data. There is no ERP import.
- The AWS configuration in [`infra`](infra) validates but has never been applied.
