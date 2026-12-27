# Milaan: an invoice exception agent

Milaan reads supplier invoices, compares each one with its purchase order and goods receipt, and clears it if everything agrees. If something is wrong, it gathers the evidence, cites the contract or policy clause that applies, drafts a message to the supplier and waits for a person to decide.

It is built for Indian GST invoices. All companies and documents in this repository are made up.

![An invoice with changed bank details: approval is locked until someone phones the supplier](docs/images/review.png)

## What it does, end to end

1. **Load** orders, receipts, suppliers and GSTR-2B from the Excel or CSV files an ERP exports. A preview shows what will change and why any row is refused.
2. **Upload** invoices. Those that agree with the order and receipt clear by themselves. The rest wait, most serious first.
3. **Decide** next to the document, with the evidence and the clause that applies. An invoice can go on hold while the supplier replies.
4. **Export** cleared and approved invoices to Excel for import into Tally. Each goes into one file only.
5. **Prove it**: a register for any period lists every problem, override, person and reason, and shows whether the log was altered.

| Role | Can do |
|---|---|
| Clerk | Upload, put on hold, phone suppliers |
| Approver | Also decide up to a personal limit, load records, export |
| Administrator | Manage people, limits, suppliers and rules, load records, export. Cannot approve invoices. |

New suppliers, supplier phone numbers, approver accounts and looser rules take effect only when a second person confirms them. Changed bank details also need a phone call to the number on record, and approving a suspected repeat or fraud takes two approvers.

An invoice clears by itself only if different people loaded its order and its receipt, and the order came before the invoice. A company where one person loads everything will review every invoice by hand.

![The home page: what to do next, and requests that need a second person](docs/images/home.png)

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

**Reading and matching, 56 synthetic invoices**

| Measure | Gemini 3.5 Flash-Lite | Fixed rules, no model |
|---|---|---|
| Readable invoices with a problem that were cleared | 0 of 36 (95% upper bound: 10%) | 0 of 32 (11%) |
| Correct invoices sent to a person anyway | 5 of 20 | 5 of 20 |
| Values read correctly from text PDFs | 700 of 700 | 699 of 700 |
| Scans read | 6 of 6, every value right | 0 of 6 |

Scans still always go to a person, because there is no text to check the model against. The 36 include 4 scans that could not have cleared for that reason. These figures were measured before the latest security fixes, which only add reasons to stop.

The first Gemini run scored 99.6% on values. Its three misses were errors in the answer key, which held details that were not printed on the page (a replaced bank account and a date with no year). The key was corrected and both readers were scored again.

**Explaining, 33 invoices with a problem** (`uv run python -m evals.explain`)

| Measure | Gemini alone | Shown to the reviewer, after code checks | Template, no model |
|---|---|---|---|
| Right next step | 29 of 33 | 33 of 33 | 33 of 33 |
| Suggested approving an invoice that must not be | 1 | 0 | 0 |
| Cited the right clause | 34 of 35 findings | same | 35 of 35 |

**The agent does not beat the template on these.** The template maps each kind of problem to a question and a next step written by the same author as the test set, so it is hard to beat on these measures. No invoice in this set has approval as the right answer, so the next eval was added.

**Applying a supplier's agreement, 28 invoices** (`uv run python -m evals.contracts`)

Each invoice bills for freight or for more than was ordered. One supplier's agreement allows it and another's does not, or only up to a limit, so the agent has to find the clause and work out its condition.

| Measure | Gemini alone | Template, no model |
|---|---|---|
| Right answer | **24 of 28** | 17 of 28 |
| Allowed by the agreement, and suggested approving | 7 of 11 | 0 of 11 |
| Not allowed, and suggested approving | **0 of 17** | 0 of 17 |
| Cited the clause that decides | 19 of 26 | 26 of 26 |

The code checks changed none of these answers. The template cites well because its search questions were written for these two problems, but it can never say that a clause is met. All four of Gemini's misses are over-deliveries the agreement allows, where it cited our general policy, did not cite the supplier's own clause, and asked for a correction. That costs time, not money. The expected answers were committed before any model saw the cases, this is the first run, and the prompt was not changed for it. It is one run of one small model, and the same author wrote the agreements.

In one run the model cited the clause that forbids acting on new bank details, wrote that the supplier must be phoned, and still suggested approval. Code now decides which findings an agreement can excuse at all, and sends suspected fraud and repeats to rejection. That check was written after seeing these cases, so 33 of 33 shows it works on them, not that it would score the same on new ones.

**What these numbers do not show.** The same author wrote the invoices, the rules and the answer keys, and the PDFs are clean. **They do not predict accuracy on real invoices.** An independent review found five kinds of bad invoice that an earlier version cleared while this table already said zero. Those are now part of the test set. Each model was scored once.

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

Choose a demo account on the sign-in page, or sign in as `clerk`, `approver`, `junior` (limit ₹1,00,000) or `admin` `@example.com` with `demo-only-password`. Sixteen sample invoices are processed on first start.

It runs without a model. To have invoices read and explained by one, copy `api/.env.example` to `api/.env` and add a key.

**Gemini, free tier:** create a key at [aistudio.google.com/apikey](https://aistudio.google.com/apikey) and set `GEMINI_API_KEY`. Gemini 3.5 Flash-Lite is used first, because 3.8 Flash was often overloaded on the free tier when tested. 3.8 Flash takes over when Flash-Lite fails. Google may use free tier content to improve its products, so send made-up invoices only. Production refuses to start with a free key.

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
uv run python -m evals.explain                # the agent: right clause, right next step
uv run python -m evals.contracts              # the agent: does this supplier's agreement allow it
uv run python -m evals.run --limit 5          # first configured model, 5 invoices
uv run python -m evals.run                    # all 56, paced at 5 a minute. Can cost money on a paid key.
```

A model run saves each answer, so if a daily limit stops it, the next run continues from there. The score belongs to one model: fallbacks are switched off.

CI is set up to run the tests and the evals on every change, and to fail if an invoice with a known problem is ever cleared. It has not completed a run yet, because Actions is blocked on the owner's account.

## Known limits

- No real supplier invoices have been tested. Gemini 3.5 Flash-Lite is the only model scored; Claude and OpenAI have not been run.
- An item described differently from the order is sent to a person, even when it is the same thing.
- A document that cannot be read has to be handled outside the system. There is no form for typing it in.
- Records come in as files. There is no live connection to an ERP. The export has not been tried in Tally itself.
- There is no two-step sign-in, email or automatic deletion of old invoices.
- The AWS configuration in [`infra`](infra) validates but has never been applied. The Docker images have never been built.
