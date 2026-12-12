"""Milestone 2, Step 2: break it first.

A deliberately naive transfer: read the balance, check it in code, then
update. No row locks. 100 parallel ₹10 transfers out of a ₹500 wallet.

Two naive variants:
  absolute  UPDATE accounts SET balance = <value we read> - amount
            -> lost updates: many more than 50 "succeed", the stored balance is wrong
  relative  UPDATE accounts SET balance = balance - amount
            -> overdraft attempts; only the CHECK (balance >= 0) constraint stops them

Then the real code path (app/ledger.py: SELECT ... FOR UPDATE in id order) for comparison.

Runs in its own scratch database so it never touches real data:
    python scripts/break_it.py
"""
import os
import sys
import threading
import time

import psycopg
from psycopg.rows import dict_row

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

BASE = os.environ.get("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/wallet")
SCRATCH = BASE.rpartition("/")[0] + "/wallet_break_it"
N, AMOUNT, START = 100, 1_000, 50_000


def fresh_db():
    with psycopg.connect(BASE.rpartition("/")[0] + "/postgres", autocommit=True) as c:
        c.execute("DROP DATABASE IF EXISTS wallet_break_it WITH (FORCE)")
        c.execute("CREATE DATABASE wallet_break_it")
    from app.migrate import migrate
    migrate(SCRATCH)


def setup():
    with psycopg.connect(SCRATCH, autocommit=True, row_factory=dict_row) as c:
        with c.transaction():
            c.execute("SELECT set_config('app.actor','break_it',true)")
            u = c.execute("INSERT INTO users (name,email,phone) VALUES ('Src','s'||random()||'@x.in','+91'||(6000000000+floor(random()*1e9))::bigint) RETURNING id").fetchone()["id"]
            v = c.execute("INSERT INTO users (name,email,phone) VALUES ('Dst','d'||random()||'@x.in','+91'||(6000000000+floor(random()*1e9))::bigint) RETURNING id").fetchone()["id"]
            src = c.execute("INSERT INTO accounts (user_id,kind,name) VALUES (%s,'user_wallet','main') RETURNING id", (u,)).fetchone()["id"]
            dst = c.execute("INSERT INTO accounts (user_id,kind,name) VALUES (%s,'user_wallet','main') RETURNING id", (v,)).fetchone()["id"]
            from app import ledger
            ledger.topup(c.cursor(), wallet_id=src, amount=START)
        return src, dst


def naive_transfer(src, dst, mode, results):
    try:
        with psycopg.connect(SCRATCH, autocommit=True, row_factory=dict_row) as c:
            with c.transaction():
                c.execute("SELECT set_config('app.actor','break_it',true)")
                bal = c.execute("SELECT balance FROM accounts WHERE id = %s", (src,)).fetchone()["balance"]
                if bal < AMOUNT:                         # the check, in application code
                    results.append("insufficient")
                    return
                time.sleep(0.005)                         # a little real-world latency
                t = c.execute("INSERT INTO transfers (type,status,amount,from_account_id,to_account_id) "
                              "VALUES ('p2p','completed',%s,%s,%s) RETURNING id", (AMOUNT, src, dst)).fetchone()["id"]
                c.execute("INSERT INTO ledger_entries (transfer_id,account_id,direction,amount) "
                          "VALUES (%s,%s,'debit',%s),(%s,%s,'credit',%s)", (t, src, AMOUNT, t, dst, AMOUNT))
                if mode == "absolute":
                    c.execute("UPDATE accounts SET balance = %s WHERE id = %s", (bal - AMOUNT, src))
                else:
                    c.execute("UPDATE accounts SET balance = balance - %s WHERE id = %s", (AMOUNT, src))
                c.execute("UPDATE accounts SET balance = balance + %s WHERE id = %s", (AMOUNT, dst))
            results.append("ok")
    except psycopg.errors.CheckViolation:
        results.append("check_violation")


def safe_transfer(src, dst, mode, results):
    from app import ledger
    from app.errors import ApiError
    try:
        with psycopg.connect(SCRATCH, autocommit=True, row_factory=dict_row) as c:
            with c.transaction():
                cur = c.cursor()
                cur.execute("SELECT set_config('app.actor','break_it',true)")
                cur.execute("UPDATE risk_rules SET enabled = enabled")  # no-op; rules read below
                ledger.p2p(cur, from_wallet_id=src, to_wallet_id=dst, amount=AMOUNT)
        results.append("ok")
    except ApiError:
        results.append("insufficient")


def run(label, fn, mode=None):
    src, dst = setup()
    results: list[str] = []
    threads = [threading.Thread(target=fn, args=(src, dst, mode, results)) for _ in range(N)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    with psycopg.connect(SCRATCH, row_factory=dict_row) as c:
        stored = c.execute("SELECT balance FROM accounts WHERE id = %s", (src,)).fetchone()["balance"]
        computed = c.execute("SELECT COALESCE(SUM(CASE WHEN direction='credit' THEN amount ELSE -amount END),0)::bigint AS b "
                             "FROM ledger_entries WHERE account_id = %s", (src,)).fetchone()["b"]
        moved = c.execute("SELECT COALESCE(SUM(amount),0)::bigint AS m FROM transfers WHERE from_account_id = %s",
                          (src,)).fetchone()["m"]
    row = (label, results.count("ok"), results.count("insufficient"), results.count("check_violation"),
           stored, computed, moved)
    print("| " + " | ".join(str(x) for x in row) + " |")
    return row


def main():
    fresh_db()
    with psycopg.connect(SCRATCH, autocommit=True) as c:
        c.execute("UPDATE risk_rules SET enabled = false")   # isolate the race from the fraud rules
    print(f"{N} parallel transfers of {AMOUNT} paise out of a wallet holding {START} paise. "
          f"Correct answer: 50 succeed, wallet ends at 0, 50,000 paise moved.\n")
    print("| variant | succeeded | rejected in code | rejected by CHECK | stored balance | balance from entries | paise moved out |")
    print("|---|---|---|---|---|---|---|")
    run("naive, absolute write (`SET balance = <read> - amt`)", naive_transfer, "absolute")
    run("naive, relative write (`SET balance = balance - amt`)", naive_transfer, "relative")
    run("real path: `SELECT ... FOR UPDATE` in id order", safe_transfer)


if __name__ == "__main__":
    main()
