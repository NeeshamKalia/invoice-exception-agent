"""Background processing with a Postgres queue. SKIP LOCKED lets several workers share it, and an
expired lease means a job from a crashed worker is picked up again."""

import logging
import threading

from psycopg.types.json import Jsonb

from . import db
from .models import Finding, MatchResult
from .safety import mask
from .workflow import process

log = logging.getLogger("worker")
MAX_ATTEMPTS = 3
LEASE = "20 minutes"  # longer than the slowest run the model time limits allow


def claim() -> dict | None:
    return db.one(
        "update jobs set attempts = attempts + 1, locked_until = now() + %s::interval where id = ("
        " select id from jobs where not done and run_after <= now() and (locked_until is null or locked_until < now())"
        " order by id for update skip locked limit 1) returning *", LEASE)


def work_once() -> bool:
    job = claim()
    if not job:
        return False
    iid = job["invoice_id"]
    if job["attempts"] > MAX_ATTEMPTS:  # earlier attempts killed the process before it could report
        give_up(iid, job, "the worker stopped during every attempt")
        return True
    try:
        db.run("update invoices set status='processing' where id=%s and status='queued'", iid)
        process(iid)
        # Only while the job is still ours: if records changed meanwhile, it was queued again and must stay queued.
        db.run("update jobs set done = true, locked_until = null, last_error = null where id = %s and locked_until = %s",
               job["id"], job["locked_until"])
    except Exception as e:
        log.exception("invoice %s failed on attempt %s", iid, job["attempts"])
        error = mask(f"{type(e).__name__}: {e}")[:500]
        if job["attempts"] < MAX_ATTEMPTS:
            db.run("update jobs set locked_until = null, last_error = %s, "
                   "run_after = now() + make_interval(secs => %s) where id = %s and locked_until = %s", error,
                   5 * 4 ** job["attempts"], job["id"], job["locked_until"])
        else:
            give_up(iid, job, error)
    return True


def give_up(invoice_id: int, job: dict, error: str) -> None:
    """After the last attempt a person takes over. An invoice is never silently lost."""
    result = MatchResult(lines=[], findings=[Finding(
        code="FAILED", severity="block", title="Processing failed",
        detail="The document could not be processed after 3 attempts. Try again, or handle it by hand.")])
    with db.pool().connection() as c, c.transaction():
        if not c.execute("update jobs set done=true, locked_until=null, last_error=%s where id=%s and locked_until=%s",
                         (error, job["id"], job["locked_until"])).rowcount:
            return
        c.execute("update invoices set status='needs_review', priority=1, match=%s where id=%s and status='processing'",
                  (Jsonb(result.model_dump(mode="json")), invoice_id))
        db.audit(c, invoice_id, "system", "processing_failed")


def retry(invoice_id: int, actor: str) -> bool:
    with db.pool().connection() as c, c.transaction():
        # A document that could not be read starts a new run: a model may be available now.
        failed = c.execute("update invoices set status='processing', match=null, report=null, "
                           "run = run + (match->'findings'->0->>'code' = 'UNREADABLE')::int "
                           "where id=%s and status='needs_review' "
                           "and match->'findings'->0->>'code' in ('FAILED','UNREADABLE')", (invoice_id,)).rowcount
        if failed:
            c.execute("update jobs set done=false, attempts=0, locked_until=null, run_after=now() where invoice_id=%s", (invoice_id,))
            db.audit(c, invoice_id, actor, "retried")
    return bool(failed)


def loop(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            if not work_once():
                stop.wait(1)
        except Exception:
            log.exception("worker loop error")
            stop.wait(5)


if __name__ == "__main__":
    from .seed import prepare

    logging.basicConfig(level="INFO")
    prepare()
    loop(threading.Event())
