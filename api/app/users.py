"""Adds a user or resets a password: python -m app.users person@company.com "Name" approver"""

import argparse
import getpass

from . import db
from .auth import hash_password

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("email")
    ap.add_argument("name")
    ap.add_argument("role", choices=["clerk", "approver", "admin"])
    a = ap.parse_args()
    password = getpass.getpass("Password (12 or more characters): ")
    if len(password) < 12:
        raise SystemExit("Too short.")
    db.run("insert into users (email, name, role, password_hash) values (%s,%s,%s,%s) on conflict (email) do update "
           "set name = excluded.name, role = excluded.role, password_hash = excluded.password_hash, active = true, "
           "session_version = users.session_version + 1",
           a.email.lower(), a.name, a.role, hash_password(password))
    with db.pool().connection() as c:
        db.audit(c, None, "server", "user_set_on_server", who=a.email.lower(), role=a.role)
    print("Saved.")
