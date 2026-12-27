import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated

import jwt
from fastapi import Cookie, Depends, HTTPException, Request

from . import db
from .config import settings

COOKIE = "session"
HOURS = 8
_N = {"n": 2**14, "r": 8, "p": 5, "maxmem": 64 * 1024 * 1024}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return salt.hex() + "$" + hashlib.scrypt(password.encode(), salt=salt, **_N).hex()


def check_password(password: str, stored: str) -> bool:
    if "|" in stored:  # two halves, each known to a different person until the owner chooses a password
        halves = zip((password.partition(".")[::2]), stored.split("|"), strict=True)
        return all([check_password(p, s) for p, s in halves])
    salt, digest = stored.split("$")
    return hmac.compare_digest(hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), **_N).hex(), digest)


DEVICE, DEVICE_DAYS = "device", 90
_DUMMY = hash_password(secrets.token_hex(16))


def device_token(user: dict) -> str:
    return jwt.encode({"device": str(user["id"]), "exp": datetime.now(UTC) + timedelta(days=DEVICE_DAYS)}, settings().app_secret,
                      algorithm="HS256")


def _known_device(token: str | None) -> str | None:
    """Whose browser this is, if they signed in on it before. It opens nothing: it only picks which failures count."""
    try:
        return jwt.decode(token or "", settings().app_secret, algorithms=["HS256"], options={"require": ["exp", "device"]})["device"]
    except jwt.PyJWTError:
        return None


def login(email: str, password: str, ip: str, device: str | None = None) -> dict:
    known = _known_device(device)
    owner = known and db.one("select email from users where id = %s", int(known))
    # Someone guessing from the same office network must not lock out a browser its owner has used before.
    keys = (f"device:{known}",) * 2 if owner and owner["email"] == email else (f"email:{email}", f"ip:{ip}")
    db.run("delete from login_failures where at < now() - interval '15 minutes'")
    counts = {r["key"]: r["n"] for r in db.rows(
        "select key, count(*) as n from login_failures where key = any(%s) group by key", list(keys))}
    if counts.get(keys[0], 0) >= 5 or counts.get(keys[1], 0) >= 30:
        raise HTTPException(429, "Too many attempts. Try again in 15 minutes.")
    user = db.one("select * from users where email = %s", email)
    # Always hash, so response time does not reveal which emails exist.
    good = check_password(password, user["password_hash"] if user else _DUMMY)
    if not user or not good or not user["active"]:
        for k in set(keys):
            db.run("insert into login_failures (key) values (%s)", k)
        raise HTTPException(401, "Email or password is wrong.")
    db.run("delete from login_failures where key = %s", keys[0])
    return user


def token(user: dict) -> str:
    now = datetime.now(UTC)
    return jwt.encode({"sub": str(user["id"]), "v": user["session_version"], "iat": now, "exp": now + timedelta(hours=HOURS)},
                      settings().app_secret, algorithm="HS256")


OPEN = {"/api/me", "/api/password", "/api/logout"}  # allowed before a temporary password is replaced


def current_user(request: Request, session: Annotated[str | None, Cookie()] = None) -> dict:
    try:
        claims = jwt.decode(session or "", settings().app_secret, algorithms=["HS256"],
                            options={"require": ["exp", "sub", "v"]})
    except jwt.PyJWTError:
        raise HTTPException(401, "Sign in to continue.") from None
    # Role is read from the database each time, so removing access takes effect at once.
    user = db.one("select id, email, name, role, approval_limit, must_change_password from users "
                  "where id = %s and active and session_version = %s", int(claims["sub"]), claims["v"])
    if not user:
        raise HTTPException(401, "Sign in to continue.")
    if user["must_change_password"] and request.url.path not in OPEN:
        raise HTTPException(403, "Choose your own password first.")
    return user


User = Annotated[dict, Depends(current_user)]


def approver(user: User) -> dict:
    if user["role"] != "approver":
        raise HTTPException(403, "Only an approver can do this.")
    return user


Approver = Annotated[dict, Depends(approver)]


def senior(user: User) -> dict:
    if user["role"] == "clerk":
        raise HTTPException(403, "Ask an approver or an administrator to do this.")
    return user


def admin(user: User) -> dict:
    if user["role"] != "admin":
        raise HTTPException(403, "Only an administrator can do this.")
    return user


Senior = Annotated[dict, Depends(senior)]
Admin = Annotated[dict, Depends(admin)]


def half() -> str:
    return secrets.token_hex(6)


def signed_out(conn, user_id: int) -> None:
    conn.execute("update users set session_version=session_version+1 where id=%s", (user_id,))


def set_hash(conn, user_id: int, stored: str, *, temporary: bool) -> dict:
    """Raising the session version signs out every other device."""
    return conn.execute("update users set password_hash=%s, must_change_password=%s, session_version=session_version+1 "
                        "where id=%s returning *", (stored, temporary, user_id)).fetchone()


def set_password(conn, user_id: int, password: str, *, temporary: bool) -> dict:
    return set_hash(conn, user_id, hash_password(password), temporary=temporary)


def same_site(request: Request) -> None:
    """CSRF guard: browsers cannot add this header from another site without a CORS preflight,
    which this API never allows."""
    if request.method not in ("GET", "HEAD") and request.headers.get("x-requested-with") != "app":
        raise HTTPException(403, "Request blocked.")
