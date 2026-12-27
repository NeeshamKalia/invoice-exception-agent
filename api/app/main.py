import json
import threading
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Path, Query, Request, Response, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import auth, confirm, db, llm, pdfimage, records, reports, storage, suppliers, worker, workflow
from .config import ROOT, settings
from .matching import num, rupees
from .safety import mask_logs
from .seed import prepare, submit
from .spreadsheets import BadFile

mask_logs()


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
        limit = 1_000_000 + (settings().max_upload_bytes if scope["path"] == "/api/invoices"
                             or scope["path"].startswith("/api/imports/") else 0)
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
    if settings().production:
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    return response


@app.get("/api/health")
def health():
    db.one("select 1 as ok")
    return {"ok": True, "demo": bool(settings().seed_demo)}


class Login(BaseModel):
    email: str = Field(max_length=200)
    password: str = Field(max_length=200)


@app.post("/api/login")
def login(body: Login, request: Request, response: Response):
    ip = request.client.host if request.client else "unknown"
    user = auth.login(body.email.strip().lower(), body.password, ip, request.cookies.get(auth.DEVICE))
    with db.pool().connection() as c:
        db.audit(c, None, user["email"], "signed_in")
    _session(response, user)
    response.set_cookie(auth.DEVICE, auth.device_token(user), max_age=auth.DEVICE_DAYS * 86400, httponly=True,
                        samesite="strict", secure=settings().production, path="/api/login")
    return {"name": user["name"], "role": user["role"]}


def _session(response: Response, user: dict) -> None:
    response.set_cookie(auth.COOKIE, auth.token(user), max_age=auth.HOURS * 3600, httponly=True,
                        samesite="strict", secure=settings().production, path="/")


def clean(text: str) -> str:
    """Control characters and lone surrogates cannot be stored, and have no place in what people type."""
    return "".join(ch for ch in text if ch.isprintable() or ch == "\n").strip()


class NewPassword(BaseModel):
    current: str = Field(max_length=200)
    new: str = Field(min_length=12, max_length=200)


@app.post("/api/password")
def change_password(body: NewPassword, user: auth.User, request: Request, response: Response):
    ip = request.client.host if request.client else "unknown"
    auth.login(user["email"], body.current, ip)  # same check and the same limit on attempts as signing in
    if body.new == body.current:
        raise HTTPException(422, "Choose a password you have not used here before.")
    with db.pool().connection() as c, c.transaction():
        fresh = auth.set_password(c, user["id"], body.new, temporary=False)
        db.audit(c, None, user["email"], "password_changed")
    _session(response, fresh)
    return {"ok": True}


@app.post("/api/logout")
def logout(request: Request, response: Response):
    """Ends the session on the server too, on every device, so a copied cookie stops working."""
    try:
        user = auth.current_user(request, request.cookies.get(auth.COOKIE))
        with db.pool().connection() as c:
            auth.signed_out(c, user["id"])
    except HTTPException:
        pass  # already signed out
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
select i.id, i.status, i.filename, i.invoice_number, i.invoice_date, i.po_number, i.total, i.created_at, i.priority,
  i.hold_reason, i.held_at, i.decided_at, i.export_id,
  coalesce(v.name, i.data->>'vendor_name') as vendor,
  coalesce((select jsonb_agg(f->>'title') from jsonb_array_elements(i.match->'findings') f), '[]') as findings,
  (select max((f->>'amount')::numeric) from jsonb_array_elements(i.match->'findings') f) as at_stake,
  count(*) over () as found
from invoices i left join vendors v on v.id = i.vendor_id
where i.status <> 'posted' and {where}
  and (%s::text = '' or concat_ws(' ', v.name, i.data->>'vendor_name', i.invoice_number, i.po_number, i.filename) ilike %s)
order by {order} limit %s offset %s
"""
GROUPS = {
    "review": "i.status = 'needs_review' and i.held_at is null",
    "held": "i.status = 'needs_review' and i.held_at is not null",
    "working": "i.status in ('queued','processing')",
    "cleared": "i.status = 'cleared'",
    "decided": "i.status in ('approved','rejected')",
}
ORDER = {"urgent": "i.priority, i.created_at, i.id", "oldest": "i.created_at, i.id", "newest": "i.id desc",
         "largest": "i.total desc nulls last, i.id"}
PAGE = 50


@app.get("/api/invoices")
def invoices(_: auth.User, group: Literal["review", "held", "working", "cleared", "decided", "all"] = "review",
             q: Annotated[str, Query(max_length=100)] = "", page: Annotated[int, Query(ge=1, le=10_000)] = 1,
             sort: Literal["urgent", "oldest", "newest", "largest"] = "urgent"):
    q = clean(q)
    like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    # Both parts come from the fixed tables above, never from the request.
    sql = LIST.format(where=GROUPS.get(group, "true"), order=ORDER[sort])
    items = db.rows(sql, q, like, PAGE, (page - 1) * PAGE)
    counts = db.one("select " + ", ".join(f"count(*) filter (where {w}) as {g}" for g, w in GROUPS.items())  # noqa: S608
                    + " from invoices i")
    return {"items": items, "counts": counts, "found": items[0]["found"] if items else 0, "page_size": PAGE}


def _invoice(invoice_id: int) -> dict:
    row = db.one("select i.*, v.name as vendor, v.phone as vendor_phone, u.name as uploader, d.name as decider, "
                 "h.name as holder from invoices i left join vendors v on v.id = i.vendor_id "
                 "left join users u on u.id = i.uploaded_by left join users d on d.id = i.decided_by "
                 "left join users h on h.id = i.held_by where i.id = %s and i.status <> 'posted'", invoice_id)
    if not row:
        raise HTTPException(404, "Invoice not found.")
    return row


BANK = ("select b.*, v.name as vendor, v.phone as vendor_phone, v.phone_changed_at, v.bank_account as old_account, v.ifsc as old_ifsc, "
        "r.name as requester, k.name as caller, z.name as closer from bank_changes b join vendors v on v.id = b.vendor_id "
        "left join users r on r.id = b.requested_by left join users k on k.id = b.called_by "
        "left join users z on z.id = b.closed_by ")


def _bank(row: dict | None, user: dict) -> dict | None:
    if not row:
        return None
    row["can_call"] = row["status"] == "open" and bool(row["vendor_phone"])
    row["can_close"] = row["status"] == "confirmed" and user["role"] == "approver"
    row["is_caller"] = row["called_by"] == user["id"]
    if row["status"] not in ("open", "confirmed"):  # the full numbers are only needed while someone is comparing them
        for key in ("bank_account", "old_account"):
            row[key] = "ending " + row[key][-4:]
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
    row["history"] = db.rows("select coalesce(u.name, a.actor) as actor, a.action, a.detail, a.at from audit_log a "
                             "left join users u on u.email = a.actor where a.invoice_id = %s order by a.id", invoice_id)
    row["usage"] = db.one("select count(*) as calls, sum(cost_usd) as cost, sum(latency_ms) as ms from llm_calls "
                          "where invoice_id = %s", invoice_id)
    row["in_gstr2b"] = reports.in_gstr2b([row])[invoice_id]
    row["bank_change"] = _bank(db.one(BANK + "where b.vendor_id = %s and (b.invoice_id = %s or b.status in "
                                      "('open','confirmed')) order by b.id desc limit 1", row["vendor_id"], invoice_id), user)
    findings = (row["match"] or {}).get("findings", [])
    waiting = row["status"] == "needs_review"
    row["can_decide"] = waiting and user["role"] == "approver" and not own
    row["can_retry"] = waiting and any(f["code"] in ("FAILED", "UNREADABLE") for f in findings[:1])
    limit, total = user["approval_limit"], row["total"] or 0
    row["blocked"] = workflow.locked(findings) if waiting else None
    if row["can_decide"] and not row["blocked"] and limit is not None and total > limit:
        row["blocked"] = "This invoice is above your approval limit."
    with db.pool().connection() as c:
        loaded = [u["id"] for u in workflow.loaders(c, row["po_number"])]
    if row["can_decide"] and not row["blocked"] and user["id"] in loaded:
        row["blocked"] = workflow.LOADED
    row["can_approve"] = row["can_decide"] and bool(row["data"] and row["match"]) and not row["blocked"]
    row["version"] = workflow.version(row["match"])
    first = db.one("select name from users where id=%s", row["first_approver"]) if row["first_seen"] == row["version"] else None
    row["first_approval"] = first and first["name"]
    row["needs_two"] = waiting and bool(workflow.TWO_PEOPLE & {f["code"] for f in findings})
    if row["can_approve"] and first and row["first_approver"] == user["id"]:
        row["can_approve"], row["blocked"] = False, workflow.APPROVED_FIRST
    row["approvers"] = [r["name"] for r in db.rows(
        "select name from users where role = 'approver' and active and id is distinct from %s and id <> all(%s) "
        "and (approval_limit is null or approval_limit >= %s) order by name", row["uploaded_by"], loaded, total)]
    return row


@app.get("/api/invoices/{invoice_id}/file")
def file(invoice_id: int, _: auth.User):
    return Response(storage.get(_invoice(invoice_id)["file_key"]), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="invoice-{invoice_id}.pdf"'})


@app.get("/api/invoices/{invoice_id}/pages")
def pages(invoice_id: int, _: auth.User):
    count = pdfimage.draw(storage.get(_invoice(invoice_id)["file_key"]), 0)
    if not count:
        raise HTTPException(422, "This document cannot be shown as pictures.")
    return {"pages": min(int(count), settings().max_pages)}


@app.get("/api/invoices/{invoice_id}/pages/{page}")
def page_image(invoice_id: int, page: Annotated[int, Path(ge=1, le=100)], _: auth.User):
    image = pdfimage.draw(storage.get(_invoice(invoice_id)["file_key"]), page)
    if not image:
        raise HTTPException(404, "Page not found.")
    return Response(image, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


class Decision(BaseModel):
    seen: str = Field(default="", max_length=20)  # the version of the result that was on the screen
    action: Literal["approve", "reject"]
    note: str = Field(default="", max_length=1000)


@app.post("/api/invoices/{invoice_id}/decision")
def decide(invoice_id: int, body: Decision, user: auth.Approver):
    row = _invoice(invoice_id)
    if row["uploaded_by"] == user["id"]:
        raise HTTPException(403, "You uploaded this invoice, so someone else must decide it.")
    note = clean(body.note)
    if len(note) < 5:
        raise HTTPException(422, "Write a short reason for your decision.")
    return {"status": workflow.decide(invoice_id, action=body.action, note=note, user=user, seen=body.seen)}


@app.post("/api/invoices/{invoice_id}/retry", status_code=202)
def retry(invoice_id: int, user: auth.User):
    if not worker.retry(invoice_id, user["email"]):
        raise HTTPException(409, "Only invoices that could not be read can be tried again.")
    return {"ok": True}


class Hold(BaseModel):
    reason: str = Field(default="", max_length=500)
    on: bool


@app.post("/api/invoices/{invoice_id}/hold")
def hold(invoice_id: int, body: Hold, user: auth.User):
    reason = clean(body.reason)
    if body.on and len(reason) < 5:
        raise HTTPException(422, "Write what you are waiting for.")
    with db.pool().connection() as c, c.transaction():
        if not body.on:
            c.execute("select pg_advisory_xact_lock(7004)")  # taken first, in the same order as everywhere else
        done = c.execute("update invoices set hold_reason=%s, held_by=%s, held_at=case when %s then now() end "
                         "where id=%s and status='needs_review' and (held_at is null) = %s",
                         (reason if body.on else None, user["id"] if body.on else None, body.on, invoice_id, body.on)).rowcount
        if not done:
            raise HTTPException(409, "This invoice has already moved on. Reload the page.")
        if not body.on:  # it may have passed every check while it was held
            workflow.recheck(c, "id = %s and match->'findings' @> '[{\"code\": \"ON_HOLD\"}]'", invoice_id)
        db.audit(c, invoice_id, user["email"], "held" if body.on else "released", **({"note": reason} if body.on else {}))
    return {"ok": True}


@app.exception_handler(workflow.Conflict)
def conflict(_: Request, e: workflow.Conflict):
    return JSONResponse({"detail": str(e)}, 409)


@app.exception_handler(BadFile)
def bad_file(_: Request, e: BadFile):
    return JSONResponse({"detail": str(e)}, 422)


# Suppliers and bank changes

@app.post("/api/invoices/{invoice_id}/bank-change", status_code=201)
def start_bank_change(invoice_id: int, user: auth.User):
    _invoice(invoice_id)
    return {"id": suppliers.request_change(invoice_id, user)}


class Call(BaseModel):
    person: str = Field(max_length=100)
    note: str = Field(default="", max_length=500)
    confirmed: bool


@app.post("/api/bank-changes/{change_id}/call")
def bank_call(change_id: int, body: Call, user: auth.User):
    person = clean(body.person)
    if len(person) < 2:
        raise HTTPException(422, "Write the name of the person you spoke to.")
    suppliers.record_call(change_id, user, person=person, note=clean(body.note), confirmed=body.confirmed)
    return {"ok": True}


class Close(BaseModel):
    approve: bool


@app.post("/api/bank-changes/{change_id}/decision")
def bank_decision(change_id: int, body: Close, user: auth.Approver):
    return {"rechecked": suppliers.close(change_id, user, approve=body.approve)}


@app.get("/api/suppliers")
def supplier_list(_: auth.User):
    return {"items": db.rows(
        "select v.id, v.name, v.gstin, 'ending ' || right(v.bank_account, 4) as account, v.ifsc, v.phone, v.phone_changed_at, v.confirmed, "
        "(select b.status from bank_changes b where b.vendor_id = v.id and b.status in ('open','confirmed')) as bank_change, "
        "(select b.invoice_id from bank_changes b where b.vendor_id = v.id and b.status in ('open','confirmed')) as change_invoice, "
        "(select count(*) from invoices i where i.vendor_id = v.id and i.status <> 'posted') as invoices, "
        "(select count(*) from invoices i where i.vendor_id = v.id and i.status = 'needs_review') as waiting "
        "from vendors v order by v.name")}


class Phone(BaseModel):
    phone: str = Field(pattern=r"^\+?[\d ()-]{8,20}$")


@app.post("/api/suppliers/{vendor_id}/phone")
def supplier_phone(vendor_id: str, body: Phone, user: auth.Admin):
    suppliers.set_phone(vendor_id, body.phone.strip(), user)
    return {"ok": True}


# Records from the ERP

Kind = Literal["suppliers", "orders", "receipts", "gstr2b"]


@app.get("/api/imports")
def import_list(_: auth.Senior):
    return {"items": db.rows("select m.*, u.name as person from imports m join users u on u.id = m.user_id "
                             "order by m.id desc limit 20"),
            "columns": {k: [{"label": c.label, "required": c.required} for c in cols.values()]
                        for k, cols in records.KINDS.items()}}


@app.get("/api/imports/{kind}/template")
def import_template(kind: Kind, _: auth.Senior):
    return Response(records.template(kind), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="milaan-{kind}.csv"'})


@app.post("/api/imports/{kind}")
def import_file(kind: Kind, file: UploadFile, user: auth.Senior, save: bool = False):
    if kind == "suppliers" and user["role"] != "admin":
        raise HTTPException(403, "Only an administrator can add suppliers.")
    limit = settings().max_upload_bytes
    data = file.file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, f"The file is larger than {limit // 1024 // 1024} MB.")
    return records.load(kind, data, clean(file.filename or "file")[-120:], user, save=save,
                        limit=settings().max_import_rows)


# Reports

SHEET = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _sheet(data: bytes, name: str) -> Response:
    return Response(data, media_type=SHEET, headers={"Content-Disposition": f'attachment; filename="{name}.xlsx"'})


@app.get("/api/overview")
def overview(user: auth.User):
    return reports.overview(user)


@app.get("/api/exports")
def export_list(_: auth.Senior):
    ready = db.one(f"select count(*) as n, coalesce(sum(total), 0) as total from invoices where {reports.READY}")  # noqa: S608
    return {"ready": ready, "items": db.rows(
        "select e.id, e.at, u.name as person, count(i.id) as n, sum(i.total) as total from exports e "
        "join users u on u.id = e.user_id left join invoices i on i.export_id = e.id "
        "group by e.id, u.name order by e.id desc limit 50")}


@app.post("/api/exports", status_code=201)
def export_create(user: auth.Senior):
    new = reports.create_export(user)
    if new is None:
        raise HTTPException(409, "Every cleared and approved invoice has already been exported.")
    return {"id": new}


@app.get("/api/exports/{export_id}/file")
def export_file(export_id: int, _: auth.Senior):
    data = reports.export_file(export_id)
    if data is None:
        raise HTTPException(404, "Export not found.")
    return _sheet(data, f"milaan-tally-{export_id}")


@app.get("/api/register")
def register(user: auth.Senior, start: date, end: date):
    if not 0 <= (end - start).days <= 400:
        raise HTTPException(422, "Choose a period of up to 13 months, with the start first.")
    with db.pool().connection() as c:
        db.audit(c, None, user["email"], "register_downloaded", start=start.isoformat(), end=end.isoformat())
    return _sheet(reports.register(start, end), f"milaan-register-{start}-to-{end}")


@app.get("/api/integrity")
def integrity(_: auth.Senior):
    return reports.integrity()


# People and rules

class Person(BaseModel):
    email: str = Field(max_length=200, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    name: str = Field(min_length=2, max_length=80)
    role: Literal["clerk", "approver", "admin"]
    approval_limit: Decimal | None = Field(ge=0, le=10**12)  # required: null means no limit, so it must be said


class PersonChange(BaseModel):
    role: Literal["clerk", "approver", "admin"]
    approval_limit: Decimal | None = Field(ge=0, le=10**12)  # required: null means no limit, so it must be said
    active: bool


SENIOR = ("approver", "admin")


def _describe(role: str, limit: Decimal | None) -> str:
    if role != "approver":
        return "an administrator" if role == "admin" else "a clerk"
    return "an approver " + ("with no limit" if limit is None else f"up to {rupees(limit)}")


@app.get("/api/users")
def user_list(_: auth.Admin):
    return {"items": db.rows("select id, email, name, role, approval_limit, active, must_change_password from users "
                             "order by active desc, name")}


@app.post("/api/users", status_code=201)
def user_add(body: Person, user: auth.Admin):
    email, name = body.email.strip().lower(), clean(body.name)
    limit = body.approval_limit if body.role == "approver" else None
    # Someone who can release money starts switched off, until a second person agrees.
    senior, password = body.role in SENIOR, confirm.temporary_password()
    with db.pool().connection() as c, c.transaction():
        new = c.execute("insert into users (email, name, role, approval_limit, active, must_change_password, password_hash) "
                        "values (%s,%s,%s,%s,%s,true,%s) on conflict (email) do nothing returning id",
                        (email, name, body.role, limit, not senior, auth.hash_password(password))).fetchone()
        if not new:
            raise HTTPException(409, "Someone with this email already has an account.")
        db.audit(c, None, user["email"], "user_added", who=email, role=body.role, limit=str(limit))
        first = auth.half() if senior else None
        if senior:
            confirm.ask(c, "access", str(new["id"]), f"Give {name} ({email}), who is new, access as {_describe(body.role, limit)}",
                        {"role": body.role, "limit": limit and str(limit), "active": True, "first": auth.hash_password(first)}, user)
    return {"id": new["id"], "password": None if senior else password, "half": first, "waiting": senior}


@app.post("/api/users/{user_id}")
def user_change(user_id: int, body: PersonChange, user: auth.Admin):
    if user_id == user["id"]:
        raise HTTPException(409, "You cannot change your own role or access. Ask another administrator.")
    with db.pool().connection() as c, c.transaction():
        old = c.execute("select * from users where id = %s for update", (user_id,)).fetchone()
        if not old:
            raise HTTPException(404, "Person not found.")
        limit, had = body.approval_limit if body.role == "approver" else None, old["approval_limit"]
        more = body.active and body.role in SENIOR and (
            not old["active"] or old["role"] != body.role or (had is not None and (limit is None or limit > had)))
        if more:  # taking power away is immediate, giving it needs a second person
            # Someone may know this person's password from when they had less power, so it is replaced.
            first = auth.half() if old["role"] != body.role or not old["active"] else None
            now = _describe(old["role"], had) if old["active"] else "switched off"
            confirm.ask(c, "access", str(user_id), f"Make {old['name']} ({old['email']}), now {now}, {_describe(body.role, limit)}",
                        {"role": body.role, "limit": limit and str(limit), "active": True,
                         "first": first and auth.hash_password(first)}, user)
            return {"waiting": True, "half": first}
        # An older request must not give back what is being taken away now.
        c.execute("update confirmations set status='replaced', closed_at=now() where kind='access' and subject=%s "
                  "and status='waiting'", (str(user_id),))
        c.execute("update users set role=%s, approval_limit=%s, active=%s, session_version=session_version+1 where id=%s",
                  (body.role, limit, body.active, user_id))
        db.audit(c, None, user["email"], "user_changed", who=old["email"], role=[old["role"], body.role],
                 limit=[str(had), str(limit)], active=[old["active"], body.active])
    return {"waiting": False}


@app.post("/api/users/{user_id}/reset")
def user_reset(user_id: int, user: auth.Admin):
    if user_id == user["id"]:
        raise HTTPException(409, "Change your own password from your account page.")
    password = confirm.temporary_password()
    with db.pool().connection() as c, c.transaction():
        row = c.execute("select * from users where id = %s for update", (user_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Person not found.")
        if row["role"] in SENIOR:  # whoever sees the password could sign in as them
            first = auth.half()
            confirm.ask(c, "password", str(user_id), f"Reset the password for {row['name']} ({row['email']})",
                        {"first": auth.hash_password(first)}, user)
            return {"password": None, "half": first, "waiting": True}
        auth.set_password(c, user_id, password, temporary=True)
        db.audit(c, None, user["email"], "password_reset", who=row["email"])
    return {"password": password, "waiting": False}


@app.get("/api/confirmations")
def confirmation_list(user: auth.Senior):
    return {"items": confirm.waiting(user)}


@app.post("/api/confirmations/{request_id}")
def confirmation_decide(request_id: int, body: Close, user: auth.Senior):
    return {"half": confirm.decide(request_id, user, approve=body.approve)}


class Rules(BaseModel):
    price_tolerance_pct: Decimal = Field(ge=0, le=20)
    auto_clear_limit: Decimal = Field(ge=0, le=10**9)


@app.get("/api/settings")
def settings_get(_: auth.Senior):
    s = settings()
    return {"rules": db.rules(), "buyer_gstin": s.buyer_gstin, "storage": "Amazon S3" if s.s3_bucket else "This server",
            "models": [{"name": p.name, "model": p.model, "free": bool(getattr(p, "free", False))} for p in llm.providers()],
            "tracing": bool(s.langfuse_public_key and s.langfuse_secret_key)}


@app.post("/api/settings")
def settings_set(body: Rules, user: auth.Admin):
    old, new = db.rules(), body.model_dump()
    with db.pool().connection() as c, c.transaction():
        if any(new[k] > old[k] for k in new):  # stricter rules apply at once, looser ones need a second person
            confirm.ask(c, "rules", "rules", f"Let invoices up to {rupees(new['auto_clear_limit'])} clear by themselves, with rates up to "
                        f"{num(new['price_tolerance_pct'])}% above the order", {k: str(v) for k, v in new.items()}, user)
            return {"waiting": True}
        c.execute("update confirmations set status='replaced', closed_at=now() where kind='rules' and status='waiting'")
        confirm.save_rules(c, new)
        db.audit(c, None, user["email"], "rules_changed", **{k: [str(old[k]), str(v)] for k, v in new.items()})
    return {"waiting": False}


@app.get("/api/quality")
def quality(_: Annotated[dict, Depends(auth.current_user)]):
    path = ROOT / "evals" / "reports" / "latest.json"
    models = llm.providers()
    return {
        "now": f"{models[0].name}/{models[0].model}" if models else "rules",
        "report": json.loads(path.read_text(encoding="utf-8")) if path.exists() else None,
        "calls": db.rows("select provider, model, purpose, count(*) as calls, "
                         "count(*) filter (where not ok) as failed, "
                         "sum(cost_usd) as cost, percentile_cont(0.5) within group (order by latency_ms) as p50_ms, "
                         "percentile_cont(0.95) within group (order by latency_ms) as p95_ms "
                         "from llm_calls group by 1,2,3 order by 1,2,3"),
    }
