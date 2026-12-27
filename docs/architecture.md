# Architecture

## Steps

| Step | Code | Can a model affect it? |
|---|---|---|
| Read | `extraction.py` | Yes. Values are then looked up in the PDF's own text, and any that are missing become findings. Scans have no text to check against, so they always go to a person. |
| Match | `matching.py` | No. Pure functions on `Decimal`. |
| Explain | `investigate.py` | Yes, but only text for the reviewer. Citations must be clauses the agent retrieved in that run. |
| Wait | `workflow.py` | No. LangGraph `interrupt`, saved in Postgres. |
| Settle | `workflow.py` | No. Re-loads the records and matches again under a lock. |

## Decisions

**The matcher runs again before anything is settled.** An invoice can wait for days while other invoices bill the same receipt. Clearing and approving both take a lock, reload the records and match again. If a new problem appears, the reviewer is shown it instead of approving blind.

**Search is the simplest version that worked.** Four methods were compared on a dev and a held-out set. Hybrid search and reranking added latency without a clear gain on 56 short clauses. That may change with longer documents or searches for exact codes, and the comparison is there to be run again.

**The decision is one database transaction.** The status change and its audit entry commit together. Resuming the workflow afterwards is bookkeeping, so a failure there cannot lose or repeat a decision.

**One provider's failure ends that provider's attempt.** The next provider starts from the beginning instead of continuing a half-finished conversation, because reasoning and tool history do not carry over. If all fail, reading falls back to the fixed rules, explaining falls back to a template, and otherwise a person takes over.

**Three locks, always in the same order.** Imports take one (7003) so a receipt cannot be added twice. Sending invoices back to matching and handing them to a person share another (7004), so a change to our records lands either before the last look or after the invoice is waiting, never between. Writing to the log is a single queue (7002), so it is always the last thing a transaction does.

**A decision names the result it is about.** The page sends back the version it was showing. If the result has changed, the approval is refused and the new result is shown.

**Files from outside are opened in a separate process.** PDF text, page pictures and workbooks each have a time limit, and a memory limit on Linux. Pages are shown as pictures because built-in PDF viewers crop or fail on some devices.

**The embedded database is for development only.** `DATABASE_URL` or `DB_HOST` selects a real one, and production refuses to start without it.

## Growing it

Workers can be added freely: they share the queue safely. The first limit is likely to be model rate limits, then the 10-connection pool in each process.
