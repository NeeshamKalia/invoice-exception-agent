import atexit
from pathlib import Path

from pgvector.psycopg import register_vector
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from .config import ROOT, settings

_pool: ConnectionPool | None = None
SCHEMA = Path(__file__).with_name("schema.sql")


def _embedded_url() -> str:
    import pgserver  # development dependency

    server = pgserver.get_server(ROOT / ".devdb", cleanup_mode="stop")
    atexit.register(server.cleanup)
    return server.get_uri()


def _configure(conn) -> None:
    register_vector(conn)
    conn.commit()


def pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        url = settings().database_url or _embedded_url()
        with ConnectionPool(url, min_size=1, max_size=1) as setup, setup.connection() as c:
            c.execute("select pg_advisory_xact_lock(7001)")
            c.execute(SCHEMA.read_text(encoding="utf-8"))
        # autocommit + dict rows are what the LangGraph checkpointer needs too
        _pool = ConnectionPool(url, min_size=1, max_size=10, configure=_configure,
                               kwargs={"row_factory": dict_row, "autocommit": True})
        _pool.wait()
    return _pool


def close() -> None:
    global _pool
    if _pool:
        _pool.close()
        _pool = None


def rows(sql: str, *args) -> list[dict]:
    with pool().connection() as c:
        return c.execute(sql, args).fetchall()


def one(sql: str, *args) -> dict | None:
    found = rows(sql, *args)
    return found[0] if found else None


def run(sql: str, *args) -> int:
    with pool().connection() as c:
        return c.execute(sql, args).rowcount


def rules(conn=None) -> dict:
    """Limits an administrator can change. The environment gives the starting values."""
    s = settings()
    sql = "select key, value from rules"
    # Callers that hold a connection pass it: asking the pool for a second one can stall everybody.
    saved = {r["key"]: r["value"] for r in (conn.execute(sql) if conn else rows(sql))}
    return {k: saved.get(k, getattr(s, k)) for k in ("price_tolerance_pct", "auto_clear_limit")}


def audit(conn, invoice_id: int | None, actor: str, action: str, **detail) -> None:
    conn.execute("insert into audit_log (invoice_id, actor, action, detail) values (%s,%s,%s,%s)",
                 (invoice_id, actor, action, Jsonb(detail)))
