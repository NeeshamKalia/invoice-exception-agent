# Security

## Who might attack this

Someone sending a false invoice, by email or through a clerk. They control everything in the PDF. The other is one employee acting alone, whatever their role. The aim is that paying a false invoice always takes two people inside the company.

## Controls

| Threat | Control |
|---|---|
| Instructions hidden in an invoice | Only code can clear an invoice. Agent tools are read-only and take no supplier or invoice id. Known phrasings also raise a finding, but this is a tripwire and can be evaded. |
| The model invents or alters a value | Numbers, tax ids, order number and bank details must appear in the PDF text |
| The model leaves something out | Code collects every account number and IFSC in the text and compares them all. More than one invoice in a file is a finding. |
| The model invents a clause | Citations not retrieved in the same run are removed, and an approval suggestion without them is not shown |
| Changed bank details | Approval is locked. Someone phones the number on record, and a different approver confirms. No supplier message is drafted, because the contact details may be false too. |
| Self-approval | The uploader cannot decide. Whoever loaded the order or receipt cannot approve either. Approvers have limits, and loading records does not get around them. |
| One dishonest administrator | A second person confirms new suppliers, phone numbers, approver and administrator accounts, their password resets, higher limits and looser rules. Each of the two gets half of the temporary password, so neither can sign in as the new person. Gaining power always replaces the old password. Taking access away is immediate. |
| Records written to fit an invoice | An invoice does not clear by itself if one person loaded both the order and the receipt, or if the order was loaded or changed after the invoice arrived |
| Suspected fraud or repeats | Two approvers have to agree. An invoice from a supplier not on record cannot be approved at all. |
| False or repeated records | Files cannot change bank or phone details. Receipts load whole and once. Unclear columns and numbers are refused, not guessed. |
| Approving something not seen | The decision carries the version of the result on the screen |
| Two people deciding at once | Lock plus a status check. Exactly one succeeds. |
| Editing history | A trigger blocks changes to `audit_log`, and each entry is sealed with the one before. A database owner could rebuild the whole chain, so the seal and count are also in every downloaded register and in the server log. |
| Password guessing | scrypt, 5 failures per email and 30 per address in 15 minutes. A browser its owner has signed in on before has its own count, so guessing from the same network does not lock everyone out. |
| Request forgery | `SameSite=Strict` cookie plus a required header, and no CORS |
| Hostile files | Bodies over the limit are refused before parsing. PDFs and workbooks are opened in separate processes with time limits (and memory limits on Linux). Workbooks are measured before they are unpacked. Exported text is never a formula. Page limit, files stored under their hash, client names never used as paths |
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

## What the second review found

A second independent review covered imports, bank checks, limits, exports and the log. It reported seventeen points. The most serious:

1. An approver could load an order and receipt so that an invoice above their limit cleared by itself
2. An administrator alone could change a supplier's phone number and create an approver
3. The ordered quantity could be loaded as the received quantity
4. One receipt written three ways counted three times
5. An invoice on hold could still clear
6. Goods could be billed twice if the order number was written differently
7. An approval could apply to problems the approver had not seen
8. Retrying a failed invoice removed its warnings

While fixing these, one more came up: an administrator could add a false supplier with its own order and receipt. The rest were a deadlock, connection exhaustion, a stranded job, wrongly read numbers, workbooks that exhaust memory, and gaps in the log's tamper check. All are fixed, with tests in `tests/test_controls.py`. The next audit checked them.

## What the third audit found

A different model audited the whole project and ran its attacks. The most serious:

1. Whoever confirmed a new approver received that account's password, so one person could act as two approvers
2. One approver could approve an invoice from a supplier nobody had checked
3. An administrator could load an order and receipt that made an invoice clear
4. An administrator could demote an approver, learn a new password and promote them again
5. A second bank account printed as `A/c No.99887766554433` was not seen
6. Goods paid for without an order could be billed again with one
7. The test suite failed when run in one go
8. A supplier confirmation listed only the first five suppliers but accepted them all

It also found that 30 wrong passwords from one network blocked everyone on it, unmasked error traces, an AWS setup with no way to create the first user, and README figures that left out the template's score. All are fixed, with tests in `tests/test_audit.py` where a test is possible. Nobody independent has reviewed these latest fixes.

## What remains possible

- Two people working together, such as a clerk who invents the phone call and an approver who confirms it.
- An approver can approve an invoice with no order, or with an order that arrived late, on their own up to their limit, if the supplier is on record. The register marks it as approved despite a problem.
- An administrator can reset a clerk's password and act as that clerk. They still need a second person to release money to a new account.
- Anyone who can run commands on the server, including `python -m app.users`, or who owns the database.

## Not done

No penetration test, single sign-on, second factor or malware scanning. Changing a password or losing access ends every session at once. The first production users are created with a command, `python -m app.users`.
