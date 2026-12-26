# Security

## Who might attack this

Someone sending a false invoice, by email or through a clerk. They control everything in the PDF. A second concern is an employee approving their own invoice.

## Controls

| Threat | Control |
|---|---|
| Instructions hidden in an invoice | Only code can clear an invoice. Agent tools are read-only and take no supplier or invoice id. Known phrasings also raise a finding, but this is a tripwire and can be evaded. |
| The model invents or alters a value | Numbers, tax ids, order number and bank details must appear in the PDF text |
| The model leaves something out | Code collects every account number and IFSC in the text and compares them all. More than one invoice in a file is a finding. |
| The model invents a clause | Citations not retrieved in the same run are removed, and an approval suggestion without them is not shown |
| Changed bank details | Always a finding. No supplier message is drafted, because the contact details may be false too. |
| Self-approval | The uploader cannot decide, and only approvers can |
| Two people deciding at once | Lock plus a status check. Exactly one succeeds. |
| Editing history | A trigger blocks changes to `audit_log`. A database owner could still disable the trigger. |
| Password guessing | scrypt, 5 failures per email and 30 per address in 15 minutes |
| Request forgery | `SameSite=Strict` cookie plus a required header, and no CORS |
| Hostile files | Bodies over the limit are refused before parsing. PDFs are opened in a separate process with a 20-second limit (and a memory limit on Linux). Page limit, files stored under their hash, client names never used as paths |
| Leaks through logs and traces | GSTIN, PAN, account, IFSC, email and phone patterns are masked. Bank details are left out of the explain step. |

## What leaves the system

With a model enabled, the whole PDF goes to the provider for reading, bank details included. Google may use content sent on Gemini's free tier to improve its products, so production refuses a free key. Check that this is acceptable for your suppliers' data before using real invoices.

## What the review found

An independent review of the first version reproduced twelve defects. The five most serious let a bad invoice clear:

1. Changed bank details under a label the reader did not know
2. Goods approved under another name, then billed again
3. A second invoice in the same PDF
4. Another size or type of the ordered item
5. A repeated invoice with an unreadable date

The others were an invoice stuck after a failed decision, approval on outdated numbers, exhausted database connections, slow PDFs blocking the worker, large uploads accepted before sign-in, production checks skipped by a typo in `APP_ENV`, and eval figures that flattered the system. All are fixed, and each has a test in `tests/test_regressions.py` or a change in `evals/`.

## Not done

No penetration test, single sign-on, second factor, malware scanning or session revocation before the 8-hour expiry. The first setup of production users is a command, `python -m app.users`.
