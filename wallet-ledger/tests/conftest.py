"""Test setup: a real Postgres database and the real API served by uvicorn on
a random port, so concurrency tests exercise real connections and row locks.

TEST_DATABASE_URL (default: DATABASE_URL with database 'wallet_test') is
dropped and recreated at the start of the session.
"""
import contextlib
import os
import random
import socket
import threading
import time
import uuid

import httpx
import psycopg
import pytest
import uvicorn
from psycopg.rows import dict_row


def _with_db(url: str, name: str) -> str:
    base, _, _ = url.rpartition("/")
    return f"{base}/{name}"


BASE_URL = os.environ.get("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/wallet")
TEST_URL = os.environ.get("TEST_DATABASE_URL", _with_db(BASE_URL, "wallet_test"))
ADMIN_URL = _with_db(TEST_URL, "postgres")


def recreate_database(url: str) -> None:
    name = url.rpartition("/")[2]
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        conn.execute(f'CREATE DATABASE "{name}"')


# Point the app at the test database before anything opens a pool.
os.environ["DATABASE_URL"] = TEST_URL
os.environ.setdefault("LLM_PROVIDER", "mock")
os.environ.setdefault("DB_POOL_MAX", "20")


@pytest.fixture(scope="session")
def database():
    recreate_database(TEST_URL)
    from app.migrate import migrate
    migrate(TEST_URL)
    yield TEST_URL


@pytest.fixture(scope="session")
def server(database):
    from app import db
    from app.main import app

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    srv = uvicorn.Server(config)
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    thread.join(timeout=5)
    db.close_pool()


@pytest.fixture
def api(server):
    with httpx.Client(base_url=server, timeout=30) as client:
        yield client


@pytest.fixture
def sql(database):
    """A plain autocommit connection for setup and assertions."""
    with psycopg.connect(database, autocommit=True, row_factory=dict_row) as conn:
        yield conn


@pytest.fixture
def rules_disabled(sql):
    """Turn fraud rules off for tests that are about something else (e.g. the stampede)."""
    sql.execute("UPDATE risk_rules SET enabled = false")
    yield
    sql.execute("UPDATE risk_rules SET enabled = true")


@contextlib.contextmanager
def using_database(url: str):
    """Temporarily point app.db at another database (for tests that corrupt data)."""
    from app import db
    old = os.environ["DATABASE_URL"]
    db.close_pool()
    os.environ["DATABASE_URL"] = url
    try:
        yield
    finally:
        db.close_pool()
        os.environ["DATABASE_URL"] = old


# ---------------------------------------------------------------------------
# API helpers
# ---------------------------------------------------------------------------
def key() -> str:
    return str(uuid.uuid4())


def post(api, path, body=None, idem=None):
    return api.post(path, json=body or {}, headers={"Idempotency-Key": idem or key()})


def new_user(api, name="Test User") -> int:
    tag = uuid.uuid4().hex[:10]
    r = post(api, "/users", {"name": name, "email": f"{tag}@example.com",
                             "phone": "+91" + str(random.randint(6_000_000_000, 9_999_999_999))})
    assert r.status_code == 201, r.text
    return r.json()["user_id"]


def new_wallet(api, user_id, name=None) -> int:
    r = post(api, f"/users/{user_id}/wallets", {"name": name or f"w-{uuid.uuid4().hex[:6]}"})
    assert r.status_code == 201, r.text
    return r.json()["wallet_id"]


def funded_wallet(api, amount, name="Test User") -> tuple[int, int]:
    uid = new_user(api, name)
    wid = new_wallet(api, uid)
    if amount:
        r = post(api, "/transfers/topup", {"wallet_id": wid, "amount": amount})
        assert r.status_code == 201, r.text
    return uid, wid


def balance(api, wallet_id) -> int:
    return api.get(f"/wallets/{wallet_id}/balance").json()["balance"]


def computed_balance(sql, account_id) -> int:
    return sql.execute(
        """SELECT COALESCE(SUM(CASE WHEN direction = 'credit' THEN amount ELSE -amount END), 0)::bigint AS b
             FROM ledger_entries WHERE account_id = %s""", (account_id,)).fetchone()["b"]


def ledger_totals(sql) -> tuple[int, int]:
    r = sql.execute("""SELECT COALESCE(SUM(amount) FILTER (WHERE direction = 'debit'), 0)::bigint AS d,
                              COALESCE(SUM(amount) FILTER (WHERE direction = 'credit'), 0)::bigint AS c
                         FROM ledger_entries""").fetchone()
    return r["d"], r["c"]
