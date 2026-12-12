"""Milestone 4 acceptance tests: the nightly books check."""
import threading

import psycopg
import pytest
from psycopg.rows import dict_row

from conftest import TEST_URL, _with_db, funded_wallet, new_user, new_wallet, post, recreate_database, using_database

RECON_URL = _with_db(TEST_URL, "wallet_recon_test")


@pytest.fixture
def seeded_db():
    """A separate database with 10,000 transfers, so corrupting it cannot affect other tests."""
    from app.migrate import migrate
    from app.seed import seed
    recreate_database(RECON_URL)
    migrate(RECON_URL)
    with psycopg.connect(RECON_URL, autocommit=True) as conn:
        out = seed(conn, users=100, wallets_per_user=2, transfers=10_000)
    assert out["transfers"] == 10_000
    with psycopg.connect(RECON_URL, autocommit=True, row_factory=dict_row) as conn:
        yield conn


def corrupt(conn, statements):
    """Write directly to the tables with triggers switched off (superuser only),
    the way a bad migration or a manual fix in psql would."""
    with conn.transaction():
        conn.execute("SET LOCAL session_replication_role = replica")
        for sql, params in statements:
            conn.execute(sql, params)


@pytest.mark.parametrize("same_account", [False, True], ids=["separate-accounts", "overlapping-accounts"])
def test_reports_exactly_the_three_corruptions(seeded_db, same_account):
    from app import reconciliation

    with using_database(RECON_URL):
        clean = reconciliation.run_reconciliation("test")
    assert clean["status"] == "ok" and clean["issues"] == []
    assert clean["counts"]["entries_checked"] == 20_000

    c = seeded_db
    t1, e1, a1 = c.execute("""SELECT t.id, e.id AS entry, e.account_id FROM transfers t
                               JOIN ledger_entries e ON e.transfer_id = t.id AND e.direction = 'debit'
                              WHERE t.type = 'p2p' ORDER BY t.id LIMIT 1""").fetchone().values()
    t2, e2 = c.execute("""SELECT t.id, e.id AS entry FROM transfers t
                           JOIN ledger_entries e ON e.transfer_id = t.id AND e.direction = 'credit'
                          WHERE t.type = 'p2p' AND t.id > %s ORDER BY t.id LIMIT 1""", (t1,)).fetchone().values()
    if same_account:
        a3 = a1          # the stored balance we break belongs to the account whose entry we changed
    else:
        a3 = c.execute("""SELECT a.id FROM accounts a WHERE a.kind = 'user_wallet'
                           AND a.id NOT IN (SELECT account_id FROM ledger_entries WHERE transfer_id IN (%s, %s))
                           ORDER BY a.id LIMIT 1""", (t1, t2)).fetchone()["id"]

    corrupt(c, [
        ("UPDATE ledger_entries SET amount = amount + 1234 WHERE id = %s", (e1,)),   # change one entry's amount
        ("DELETE FROM ledger_entries WHERE id = %s", (e2,)),                        # delete one credit
        ("UPDATE accounts SET balance = balance + 777 WHERE id = %s", (a3,)),        # change one stored balance
    ])

    with using_database(RECON_URL):
        report = reconciliation.run_reconciliation("test")

    found = sorted((i["check"], i["entity_id"]) for i in report["issues"])
    assert found == sorted([
        ("transfer_balances", t1),
        ("transfer_balances", t2),
        ("stored_balance_matches", a3),
    ]), report["issues"]
    assert report["status"] == "mismatch"
    # the report is saved: one run row, one row per problem
    saved = c.execute("SELECT count(*) AS n FROM reconciliation_issues WHERE run_id = %s",
                      (report["run_id"],)).fetchone()["n"]
    assert saved == 3
    # the job reports but never fixes
    assert c.execute("SELECT amount FROM ledger_entries WHERE id = %s", (e1,)).fetchone() is not None
    # global imbalance is noticed, and attributed to the broken transfers
    assert report["counts"]["global"]["balanced"] is False
    assert report["counts"]["global"]["explained_by_transfer_checks"] is True


def test_orphans_are_reported(seeded_db):
    from app import reconciliation
    c = seeded_db
    t = c.execute("SELECT id FROM transfers WHERE type = 'p2p' ORDER BY id DESC LIMIT 1").fetchone()["id"]
    entries = [r["id"] for r in c.execute("SELECT id FROM ledger_entries WHERE transfer_id = %s", (t,))]
    t2 = c.execute("SELECT id FROM transfers WHERE type = 'withdrawal' ORDER BY id DESC LIMIT 1").fetchone()["id"]
    corrupt(c, [
        ("DELETE FROM ledger_entries WHERE transfer_id = %s", (t,)),   # a transfer with no entries
        ("DELETE FROM risk_flags WHERE transfer_id = %s", (t2,)),
        ("DELETE FROM idempotency_keys WHERE transfer_id = %s", (t2,)),
        ("DELETE FROM transfer_status_history WHERE transfer_id = %s", (t2,)),
        ("DELETE FROM transfers WHERE id = %s", (t2,)),                # entries with no transfer
    ])
    with using_database(RECON_URL):
        report = reconciliation.run_reconciliation("test")
    found = sorted((i["check"], i["entity_type"]) for i in report["issues"])
    assert found == [("entry_has_transfer", "ledger_entry"), ("entry_has_transfer", "ledger_entry"),
                     ("transfer_has_entries", "transfer")], report["issues"]
    assert len(entries) == 2


def test_only_one_run_at_a_time(api, sql):
    from app import reconciliation
    with sql.transaction():
        sql.execute("SELECT id FROM job_locks WHERE job_name = 'reconciliation' FOR UPDATE")
        with pytest.raises(reconciliation.AlreadyRunning):
            reconciliation.run_reconciliation("test")
        r = post(api, "/admin/reconciliation/run")
        assert r.status_code == 409 and r.json()["code"] == "RECONCILIATION_RUNNING"


def test_consistent_while_transfers_are_running(api, server, sql, rules_disabled):
    """Repeatable Read: transfers committing during the run never make checks disagree."""
    import httpx
    from app import reconciliation

    _, src = funded_wallet(api, 10_000_000)
    dst = new_wallet(api, new_user(api))
    stop = threading.Event()

    def traffic():
        with httpx.Client(base_url=server, timeout=30) as client:
            while not stop.is_set():
                post(client, "/transfers", {"from_wallet_id": src, "to_wallet_id": dst, "amount": 7})
                post(client, "/transfers", {"from_wallet_id": dst, "to_wallet_id": src, "amount": 3})

    threads = [threading.Thread(target=traffic) for _ in range(4)]
    for t in threads:
        t.start()
    try:
        reports = [reconciliation.run_reconciliation("test") for _ in range(5)]
    finally:
        stop.set()
        for t in threads:
            t.join()
    assert [r["status"] for r in reports] == ["ok"] * 5, [r["issues"] for r in reports]


def test_api_run_and_fetch_report(api):
    r = post(api, "/admin/reconciliation/run")
    assert r.status_code == 201 and r.json()["status"] == "ok"
    saved = api.get(f"/admin/reconciliation/runs/{r.json()['run_id']}").json()
    assert saved["status"] == "ok" and saved["issues"] == []
