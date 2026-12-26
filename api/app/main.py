import json
import logging
import threading
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import auth, db, llm, storage, worker, workflow
from .config import ROOT, settings
from .safety import mask
from .seed import prepare, submit

logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)s %(name)s %(message)s")


class MaskFilter(logging.Filter):
    def filter(self, record):
        record.msg, record.args = mask(record.getMessage()), ()
        return True


for handler in logging.getLogger().handlers:
    handler.addFilter(MaskFilter())


@asynccontextmanager
async def lifespan(_: FastAPI):
    prepare()
    workflow.graph()
    stop, thread = threading.Event(), None
    if settings().run_worker:
        thread = threading.Thread(target=worker.loop, args=(stop,), daemon=True)
        thread.start()
    yield
    stop.set()
    if thread:
        thread.join(timeout=20)
    db.close()


class BodyLimit:
    """Stops large bodies before they are parsed. FastAPI reads uploads before it checks who is asking."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        limit = 1_000_000 + (settings().max_upload_bytes if scope["path"] == "/api/invoices" else 0)
        length = dict(scope["headers"]).get(b"content-length", b"0")
        if not length.isdigit() or int(length) > limit:
            return await JSONResponse({"detail": "The file is too large."}, 413)(scope, receive, send)
        seen = 0

        async def counted():
            nonlocal seen
            message = await receive()
            seen += len(message.get("body", b""))
            if seen > limit:
                raise HTTPException(413, "The file is too large.")
            return message

        await self.app(scope, counted, send)


app = FastAPI(title="Invoice exception agent", lifespan=lifespan, dependencies=[Depends(auth.same_site)],
              docs_url=None if settings().production else "/api/docs", redoc_url=None,
              openapi_url=None if settings().production else "/api/openapi.json")


app.add_middleware(BodyLimit)


@app.middleware("http")
async def headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    return response


@app.get("/api/health")
def health():
    db.one("select 1 as ok")
    return {"ok": True}


class Login(BaseModel):
    email: str = Field(max_length=200)
    password: str = Field(max_length=200)


@app.post("/api/login")
def login(body: Login, request: Request, response: Response):
    ip = request.client.host if request.client else "unknown"
    user = auth.login(body.email.strip().lower(), body.password, ip)
    response.set_cookie(auth.COOKIE, auth.token(user), max_age=auth.HOURS * 3600, httponly=True,
                        samesite="strict", secure=settings().production, path="/")
    return {"name": user["name"], "role": user["role"]}


@app.post("/api/logout")
def logout(response: Response):
    response.delete_cookie(auth.COOKIE, path="/")
    return {"ok": True}


@app.get("/api/me")
def me(user: auth.User):
    models = [f"{p.name}/{p.model}" for p in llm.providers()]
    return {**user, "models": models}


@app.post("/api/invoices", status_code=202)
def upload(file: UploadFile, user: auth.User):
    limit = settings().max_upload_bytes
    data = file.file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, f"The file is larger than {limit // 1024 // 1024} MB.")
    if not data.startswith(b"%PDF-"):
        raise HTTPException(415, "Upload a PDF file.")
    name = "".join(ch for ch in (file.filename or "invoice.pdf") if ch.isprintable())[-120:]
    invoice_id = submit(data, name, user)
    if invoice_id is None:
        raise HTTPException(409, "This exact file has already been uploaded.")
    return {"id": invoice_id}


LIST = """
select i.id, i.status, i.filename, i.invoice_number, i.invoice_date, i.po_number, i.total, i.created_at,
  coalesce(v.name, i.data->>'vendor_name') as vendor,
  coalesce((select jsonb_agg(f->>'title') from jsonb_array_elements(i.match->'findings') f), '[]') as findings,
  (select max((f->>'amount')::numeric) from jsonb_array_elements(i.match->'findings') f) as at_stake
from invoices i left join vendors v on v.id = i.vendor_id
where i.status <> 'posted' and i.status = any(%s) order by i.id desc limit 200
"""
GROUPS = {
    "review": ["needs_review"], "working": ["queued", "processing"], "cleared": ["cleared"],
    "decided": ["approved", "rejected"],
}


@app.get("/api/invoices")
def invoices(_: auth.User, group: Literal["review", "working", "cleared", "decided"] = "review"):
    by_status = {r["status"]: r["n"] for r in db.rows("select status, count(*) as n from invoices group by status")}
    return {"items": db.rows(LIST, GROUPS[group]),
            "counts": {g: sum(by_status.get(s, 0) for s in names) for g, names in GROUPS.items()}}


def _invoice(invoice_id: int) -> dict:
    row = db.one("select i.*, v.name as vendor, u.name as uploader, d.name as decider from invoices i "
                 "left join vendors v on v.id = i.vendor_id left join users u on u.id = i.uploaded_by "
                 "left join users d on d.id = i.decided_by where i.id = %s and i.status <> 'posted'", invoice_id)
    if not row:
        raise HTTPException(404, "Invoice not found.")
    return row


@app.get("/api/invoices/{invoice_id}")
def invoice(invoice_id: int, user: auth.User):
    row = _invoice(invoice_id)
    own = row["uploaded_by"] == user["id"]
    for key in ("sha256", "file_key"):
        row.pop(key)
    if row["data"] and row["data"].get("bank_account"):
        row["data"]["bank_account"] = "ending " + row["data"]["bank_account"][-4:]
    for key in ("printed_accounts", "printed_ifsc"):
        (row["data"] or {}).pop(key, None)
    row["history"] = db.rows("select actor, action, detail, at from audit_log where invoice_id = %s order by id",
                             invoice_id)
    row["usage"] = db.one("select count(*) as calls, sum(cost_usd) as cost, sum(latency_ms) as ms from llm_calls "
                          "where invoice_id = %s", invoice_id)
    row["can_decide"] = row["status"] == "needs_review" and user["role"] == "approver" and not own
    failed = any(f["code"] == "FAILED" for f in (row["match"] or {}).get("findings", []))
    row["can_approve"] = row["can_decide"] and bool(row["data"]) and not failed
    return row


@app.get("/api/invoices/{invoice_id}/file")
def file(invoice_id: int, _: auth.User):
    return Response(storage.get(_invoice(invoice_id)["file_key"]), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="invoice-{invoice_id}.pdf"'})


class Decision(BaseModel):
    action: Literal["approve", "reject"]
    note: str = Field(default="", max_length=1000)


@app.post("/api/invoices/{invoice_id}/decision")
def decide(invoice_id: int, body: Decision, user: auth.Approver):
    row = _invoice(invoice_id)
    if row["uploaded_by"] == user["id"]:
        raise HTTPException(403, "You uploaded this invoice, so someone else must decide it.")
    # Control characters and lone surrogates cannot be stored, and have no place in a reason.
    note = "".join(ch for ch in body.note if ch.isprintable() or ch == "\n").strip()
    if len(note) < 5:
        raise HTTPException(422, "Write a short reason for your decision.")
    try:
        return {"status": workflow.decide(invoice_id, action=body.action, note=note, user=user)}
    except workflow.Conflict as e:
        raise HTTPException(409, str(e)) from None


@app.post("/api/invoices/{invoice_id}/retry", status_code=202)
def retry(invoice_id: int, user: auth.User):
    if not worker.retry(invoice_id, user["email"]):
        raise HTTPException(409, "Only invoices that failed to process can be tried again.")
    return {"ok": True}


@app.get("/api/quality")
def quality(_: Annotated[dict, Depends(auth.current_user)]):
    path = ROOT / "evals" / "reports" / "latest.json"
    return {
        "report": json.loads(path.read_text(encoding="utf-8")) if path.exists() else None,
        "calls": db.rows("select provider, model, purpose, count(*) as calls, "
                         "count(*) filter (where not ok) as failed, "
                         "sum(cost_usd) as cost, percentile_cont(0.5) within group (order by latency_ms) as p50_ms, "
                         "percentile_cont(0.95) within group (order by latency_ms) as p95_ms "
                         "from llm_calls group by 1,2,3 order by 1,2,3"),
    }
