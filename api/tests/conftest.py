import os

os.environ.update(LLM_MODE="rules", SEED_DEMO="true", RUN_WORKER="false", APP_ENV="development")

import json

import pytest

from app import db
from app.config import ROOT, settings


@pytest.fixture(scope="session")
def data():
    d = json.loads((ROOT / "data" / "refs.json").read_text(encoding="utf-8"))
    d["cases"] = {c["id"]: c for c in json.loads((ROOT / "data" / "cases.json").read_text(encoding="utf-8"))}
    return d


@pytest.fixture(scope="session")
def client(tmp_path_factory):
    """A throwaway database: in CI from TEST_DATABASE_URL, locally an embedded server in a temp folder."""
    from fastapi.testclient import TestClient

    from app import storage

    storage.LOCAL = tmp_path_factory.mktemp("files")
    server = None
    if url := os.environ.get("TEST_DATABASE_URL"):
        settings().database_url = url
    else:
        import pgserver

        server = pgserver.get_server(tmp_path_factory.mktemp("pg"), cleanup_mode="stop")
        settings().database_url = server.get_uri()
    from app.main import app
    from app.worker import work_once

    with TestClient(app, headers={"x-requested-with": "app"}) as c:
        while work_once():
            pass
        yield c
    db.close()
    if server:
        server.cleanup()


@pytest.fixture(autouse=True)
def leave_nothing_behind(request):
    """Tests share one database, so what one leaves must not change the result of the next."""
    yield
    if "client" in request.fixturenames:
        from app.worker import work_once

        while work_once():
            pass
        db.run("update users set approval_limit=100000 where email='junior@example.com'")
        # Goods paid for without an order make later invoices for similar goods wait, as they should.
        db.run("update invoices set status='rejected' where status='approved' and match->'findings' @> '[{\"code\": \"NO_PO\"}]'")


@pytest.fixture
def as_user(client):
    def go(role):
        client.cookies.clear()
        r = client.post("/api/login", json={"email": f"{role}@example.com", "password": "demo-only-password"})
        assert r.status_code == 200
        return client

    return go
