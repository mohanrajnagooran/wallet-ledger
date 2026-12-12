"""Milestones 4 and 5 performance lab, on ~1 million ledger entries.

  1. EXPLAIN ANALYZE every reconciliation check
  2. Statement pagination: OFFSET 100000 vs a keyset cursor, on a wallet with 150k entries
  3. Fraud rules: the plan of each rule query, and how much time the rules add to a transfer

Builds its own database (wallet_perf) so real data is never touched:
    python scripts/perf_lab.py            # prints markdown
"""
import os
import statistics
import sys
import time

import psycopg
from psycopg.rows import dict_row

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

BASE = os.environ.get("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/wallet")
PERF = BASE.rpartition("/")[0] + "/wallet_perf"
TRANSFERS = int(os.environ.get("PERF_TRANSFERS", "500000"))
WHALE_ENTRIES = 150_000


def build():
    with psycopg.connect(BASE.rpartition("/")[0] + "/postgres", autocommit=True) as c:
        c.execute("DROP DATABASE IF EXISTS wallet_perf WITH (FORCE)")
        c.execute("CREATE DATABASE wallet_perf")
    from app.migrate import migrate
    from app.seed import seed
    migrate(PERF)
    with psycopg.connect(PERF, autocommit=True) as conn:
        out = seed(conn, users=1000, wallets_per_user=2, transfers=TRANSFERS)
        whale, others = out["wallet_ids"][0], out["wallet_ids"][1:]
        # one very busy wallet for the pagination test
        with conn.transaction():
            cur = conn.cursor()
            cur.execute("SELECT max(id) FROM transfers")
            before = cur.fetchone()[0]
            cur.execute("SELECT id FROM accounts WHERE kind = 'system_cash_in'")
            cash_in = cur.fetchone()[0]
            cur.execute("""INSERT INTO transfers (type, status, amount, from_account_id, to_account_id, created_at)
                           VALUES ('topup', 'completed', 10000000000, %s, %s, now() - interval '89 days')""",
                        (cash_in, whale))
            cur.execute("""INSERT INTO transfers (type, status, amount, from_account_id, to_account_id, note, created_at)
                           SELECT 'p2p', 'completed', 100, %s, (%s::bigint[])[1 + g %% %s], 'whale',
                                  now() - make_interval(secs => random() * 88 * 86400)
                             FROM generate_series(1, %s) g""",
                        (whale, others, len(others), WHALE_ENTRIES - 1))
            cur.execute("""INSERT INTO ledger_entries (transfer_id, account_id, direction, amount, created_at)
                           SELECT id, from_account_id, 'debit', amount, created_at FROM transfers WHERE id > %(b)s
                           UNION ALL
                           SELECT id, to_account_id, 'credit', amount, created_at FROM transfers WHERE id > %(b)s""",
                        {"b": before})
            cur.execute("""UPDATE accounts a SET balance = a.balance + s.net
                             FROM (SELECT account_id, SUM(CASE WHEN direction='credit' THEN amount ELSE -amount END) net
                                     FROM ledger_entries WHERE transfer_id > %s GROUP BY account_id) s
                            WHERE a.id = s.account_id""", (before,))
        conn.execute("VACUUM ANALYZE")
    return whale


def explain(cur, sql, params=None):
    cur.execute("EXPLAIN (ANALYZE, BUFFERS, COSTS OFF) " + sql, params)
    lines = [r["QUERY PLAN"] for r in cur.fetchall()]
    total = next((l for l in lines if l.startswith("Execution Time")), "")
    return "\n".join(lines), total


def section(title, sql, params, cur):
    plan, total = explain(cur, sql, params)
    print(f"### {title}\n\n**{total}**\n\n<details><summary>plan</summary>\n\n```\n{plan}\n```\n</details>\n")
    return total


def main():
    t0 = time.time()
    whale = build()
    from app import reconciliation as r
    with psycopg.connect(PERF, autocommit=True, row_factory=dict_row) as conn:
        cur = conn.cursor()
        cur.execute("SELECT (SELECT count(*) FROM ledger_entries) e, (SELECT count(*) FROM transfers) t, "
                    "(SELECT count(*) FROM accounts) a")
        sizes = cur.fetchone()
        print(f"Data: {sizes['e']:,} ledger entries, {sizes['t']:,} transfers, {sizes['a']:,} accounts "
              f"(built in {time.time() - t0:.0f}s). PostgreSQL {conn.info.server_version // 10000}, "
              f"2 vCPU container, default settings.\n")

        print("## 1. Reconciliation checks\n")
        summary = []
        for title, key, params in [
            ("Check 1: everything balances (global sums)", "SQL_GLOBAL", None),
            ("Check 2: every transfer balances (GROUP BY ... HAVING)", "SQL_UNBALANCED_TRANSFERS", None),
            ("Checks 3+4: stored balances and overdrafts", "SQL_ACCOUNT_BALANCES", {"broken": []}),
            ("Check 5a: money transfers with no entries", "SQL_TRANSFERS_WITHOUT_ENTRIES", None),
            ("Check 5b: entries with no transfer", "SQL_ENTRIES_WITHOUT_TRANSFER", None),
            ("Check 5c: held/rejected transfers with entries", "SQL_NON_MONEY_TRANSFERS_WITH_ENTRIES", None),
        ]:
            summary.append((title, section(title, r.CHECKS[key], params, cur)))
        print("| check | execution time |\n|---|---|")
        for t, s in summary:
            print(f"| {t} | {s.replace('Execution Time: ', '')} |")
        print()

        print(f"## 2. Statement pagination (wallet {whale}, {WHALE_ENTRIES:,} entries)\n")
        from app.accounts import STATEMENT_SELECT
        q_off = STATEMENT_SELECT + " ORDER BY e.created_at DESC, e.id DESC LIMIT 50 OFFSET %(offset)s"
        q_first = STATEMENT_SELECT + " ORDER BY e.created_at DESC, e.id DESC LIMIT 50 OFFSET 0"
        cur.execute("""SELECT created_at, id FROM ledger_entries WHERE account_id = %s
                        ORDER BY created_at DESC, id DESC OFFSET 99999 LIMIT 1""", (whale,))
        pos = cur.fetchone()
        q_cur = STATEMENT_SELECT + """ AND (e.created_at, e.id) < (%(ts)s, %(id)s)
                 ORDER BY e.created_at DESC, e.id DESC LIMIT 50"""
        a = section("First page (OFFSET 0)", q_first, {"wallet": whale}, cur)
        b = section("OFFSET 100000", q_off, {"wallet": whale, "offset": 100000}, cur)
        c = section("Keyset cursor at the same position", q_cur, {"wallet": whale, "ts": pos["created_at"], "id": pos["id"]}, cur)
        print(f"| page | time |\n|---|---|\n| OFFSET 0 | {a[16:]} |\n| OFFSET 100000 | {b[16:]} |\n| cursor, same page | {c[16:]} |\n")

        print("## 3. Fraud rules\n")
        cur.execute("SELECT from_account_id, to_account_id FROM transfers WHERE type='p2p' ORDER BY id DESC LIMIT 1")
        pair = cur.fetchone()
        section("velocity", """SELECT count(*) FROM transfers WHERE from_account_id = %s AND type = 'p2p'
                AND status IN ('completed','held','reversed') AND created_at > now() - make_interval(secs => 600)""",
                (pair["from_account_id"],), cur)
        section("amount_spike", """SELECT count(*), avg(amount) FROM transfers WHERE from_account_id = %s
                AND type = 'p2p' AND status IN ('completed','reversed') AND created_at > now() - make_interval(days => 30)""",
                (pair["from_account_id"],), cur)
        section("new_payee_large", """SELECT EXISTS (SELECT 1 FROM transfers WHERE from_account_id = %s
                AND to_account_id = %s AND type = 'p2p' AND status IN ('completed','reversed'))""",
                (pair["from_account_id"], pair["to_account_id"]), cur)

        # time added per transfer: the real ledger.p2p, rules on vs off, rolled back each time
        from app import ledger
        cur.execute("SELECT id FROM accounts WHERE kind='user_wallet' ORDER BY id LIMIT 200")
        wallets = [x["id"] for x in cur.fetchall()]

        def bench(enabled):
            conn.execute("UPDATE risk_rules SET enabled = %s", (enabled,))
            times = []
            for i in range(400):
                src, dst = wallets[i % 200], wallets[(i + 1) % 200]
                start = time.perf_counter()
                try:
                    with conn.transaction():
                        c2 = conn.cursor()
                        ledger.p2p(c2, from_wallet_id=src, to_wallet_id=dst, amount=100)
                        raise RuntimeError("rollback")
                except RuntimeError:
                    pass
                times.append((time.perf_counter() - start) * 1000)
            times.sort()
            return statistics.median(times), times[int(len(times) * 0.95)]

        bench(False)  # warm up
        off_med, off_p95 = bench(False)
        on_med, on_p95 = bench(True)
        conn.execute("UPDATE risk_rules SET enabled = true")
        print("Whole `ledger.p2p` transaction (locks, checks, inserts), 400 runs each, rolled back:\n")
        print("| rules | median | p95 |\n|---|---|---|")
        print(f"| off | {off_med:.2f} ms | {off_p95:.2f} ms |\n| on | {on_med:.2f} ms | {on_p95:.2f} ms |")
        print(f"\nThe three rules add about **{on_med - off_med:.2f} ms** at the median.\n")


if __name__ == "__main__":
    main()
