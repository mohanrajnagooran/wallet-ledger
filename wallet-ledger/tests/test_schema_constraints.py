"""Milestone 1: the database itself refuses invalid money states,
even if application code is bypassed."""
import psycopg
import pytest

from conftest import funded_wallet, new_user, new_wallet, post


def tx(sql, *statements):
    with sql.transaction():
        for s, p in statements:
            sql.execute(s, p)


def test_user_wallet_cannot_go_negative(api, sql):
    _, w = funded_wallet(api, 100)
    with pytest.raises(psycopg.errors.CheckViolation):
        sql.execute("UPDATE accounts SET balance = -1 WHERE id = %s", (w,))


def test_system_accounts_may_go_negative(sql):
    bal = sql.execute("SELECT balance FROM accounts WHERE kind = 'system_cash_in'").fetchone()["balance"]
    assert bal <= 0


def test_ledger_entries_cannot_be_updated_or_deleted(api, sql):
    _, w = funded_wallet(api, 100)
    entry = sql.execute("SELECT id FROM ledger_entries WHERE account_id = %s", (w,)).fetchone()["id"]
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        sql.execute("UPDATE ledger_entries SET amount = 1 WHERE id = %s", (entry,))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        sql.execute("DELETE FROM ledger_entries WHERE id = %s", (entry,))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        sql.execute("TRUNCATE ledger_entries CASCADE")


def _new_transfer(sql, src, dst, amount=500, status="completed"):
    return sql.execute(
        """INSERT INTO transfers (type, status, amount, from_account_id, to_account_id)
           VALUES ('p2p', %s, %s, %s, %s) RETURNING id""", (status, amount, src, dst)).fetchone()["id"]


def test_unbalanced_or_single_leg_entries_are_refused(api, sql):
    _, a = funded_wallet(api, 1_000)
    b = new_wallet(api, new_user(api))
    with pytest.raises(psycopg.errors.CheckViolation):
        with sql.transaction():
            t = _new_transfer(sql, a, b)
            sql.execute("""INSERT INTO ledger_entries (transfer_id, account_id, direction, amount)
                           VALUES (%s, %s, 'debit', 500), (%s, %s, 'credit', 499)""", (t, a, t, b))
    with pytest.raises(psycopg.errors.CheckViolation):
        with sql.transaction():
            t = _new_transfer(sql, a, b)
            sql.execute("INSERT INTO ledger_entries (transfer_id, account_id, direction, amount) "
                        "VALUES (%s, %s, 'debit', 500)", (t, a))
    with pytest.raises(psycopg.errors.CheckViolation):   # legs on the wrong accounts
        with sql.transaction():
            t = _new_transfer(sql, a, b)
            sql.execute("""INSERT INTO ledger_entries (transfer_id, account_id, direction, amount)
                           VALUES (%s, %s, 'debit', 500), (%s, %s, 'credit', 500)""", (t, b, t, a))
    with pytest.raises(psycopg.errors.CheckViolation):   # a held transfer moves no money
        with sql.transaction():
            t = _new_transfer(sql, a, b, status="held")
            sql.execute("""INSERT INTO ledger_entries (transfer_id, account_id, direction, amount)
                           VALUES (%s, %s, 'debit', 500), (%s, %s, 'credit', 500)""", (t, a, t, b))


def test_entry_amounts_are_positive(api, sql):
    _, a = funded_wallet(api, 1_000)
    b = new_wallet(api, new_user(api))
    with pytest.raises(psycopg.errors.CheckViolation):
        with sql.transaction():
            t = _new_transfer(sql, a, b)
            sql.execute("""INSERT INTO ledger_entries (transfer_id, account_id, direction, amount)
                           VALUES (%s, %s, 'debit', -500), (%s, %s, 'credit', -500)""", (t, a, t, b))


def test_only_legal_status_changes(api, sql):
    _, a = funded_wallet(api, 1_000)
    b = new_wallet(api, new_user(api))
    t = post(api, "/transfers", {"from_wallet_id": a, "to_wallet_id": b, "amount": 100}).json()["transfer_id"]
    with pytest.raises(psycopg.errors.CheckViolation):
        sql.execute("UPDATE transfers SET status = 'held' WHERE id = %s", (t,))
    with pytest.raises(psycopg.errors.IntegrityConstraintViolation):
        sql.execute("UPDATE transfers SET amount = 1 WHERE id = %s", (t,))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        sql.execute("DELETE FROM transfers WHERE id = %s", (t,))


def test_money_columns_are_bigint(sql):
    rows = sql.execute("""SELECT table_name, column_name, data_type FROM information_schema.columns
                           WHERE table_schema = 'public' AND column_name IN ('amount', 'balance')""").fetchall()
    assert rows and all(r["data_type"] == "bigint" for r in rows), rows


def test_idempotency_key_unique_per_user(api, sql):
    uid = new_user(api)
    k = "0b8f3a3e-1111-4222-8333-444455556666"
    sql.execute("INSERT INTO idempotency_keys (user_id, key, endpoint, request_hash) VALUES (%s, %s, 'x', %s)",
                (uid, k, "a" * 64))
    with pytest.raises(psycopg.errors.UniqueViolation):
        sql.execute("INSERT INTO idempotency_keys (user_id, key, endpoint, request_hash) VALUES (%s, %s, 'y', %s)",
                    (uid, k, "b" * 64))
