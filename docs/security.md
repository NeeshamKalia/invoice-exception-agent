# Security

## Who might attack this

Someone sending a false invoice, by email or through a clerk. They control everything in the PDF. A second concern is an employee approving their own invoice.

## Controls

| Threat | Control |
|---|---|
| Instructions hidden in an invoice | Model output cannot clear an invoice. Agent tools are read-only and take no supplier or invoice id. Known phrasings also raise a finding, but this is a tripwire and can be evaded. |
| The model invents or alters a value | Invoice number, total, GSTIN, order number, bank account and rates must appear in the PDF text |
| The model invents a clause | Citations not retrieved in the same run are removed, and an approval suggestion without them is not shown |
| Changed bank details | Always a finding. No supplier message is drafted, because the contact details may be false too. |
| Self-approval | The uploader cannot decide, and only approvers can |
| Two people deciding at once | Lock plus a status check. Exactly one succeeds. |
| Editing history | A trigger blocks changes to `audit_log`. A database owner could still disable the trigger. |
| Password guessing | scrypt, 5 failures per email and 30 per address in 15 minutes |
| Request forgery | `SameSite=Strict` cookie plus a required header, and no CORS |
| Hostile files | Size and page limits, PDF signature check, files stored under their hash, client names never used as paths |
| Leaks through logs and traces | GSTIN, PAN, account, IFSC, email and phone patterns are masked. Bank details are left out of the explain step. |

## What leaves the system

With a model enabled, the whole PDF goes to the provider for reading, bank details included. Check that this is acceptable for your suppliers' data before using real invoices.

## Not done

No penetration test, single sign-on, second factor, malware scanning or session revocation before the 8-hour expiry. The first setup of production users is a command, `python -m app.users`.
