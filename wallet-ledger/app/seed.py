"""Seed script: bulk-load realistic data straight into Postgres.

    python -m app.seed                                  # 1,000 users, 2,000 wallets, 100,000 transfers
    python -m app.seed --users 1000 --transfers 500000  # ~1M ledger entries, for EXPLAIN ANALYZE

It writes through the same tables and triggers as the API (the balance
trigger checks every transfer), just in a few big statements instead of
100,000 HTTP calls. Every wallet gets one top-up first, then random peer
transfers and withdrawals spread over the last 90 days. Amounts are small
enough that no wallet ever goes below zero.
"""
import argparse
import secrets
import time

import psycopg

from . import config
from .migrate import migrate

FIRST = ["Asha", "Rahul", "Priya", "Arjun", "Meera", "Vikram", "Ananya", "Rohan", "Kavya", "Aditya",
         "Isha", "Karan", "Neha", "Siddharth", "Divya", "Aman", "Pooja", "Nikhil", "Sneha", "Varun"]
LAST = ["Sharma", "Verma", "Iyer", "Nair", "Reddy", "Gupta", "Patel", "Singh", "Das", "Menon",
        "Kapoor", "Joshi", "Rao", "Khan", "Bose", "Pillai", "Mehta", "Chopra", "Kulkarni", "Banerjee"]

TOPUP_PAISE = 5_000_000          # ₹50,000 per wallet
MIN_PAISE, MAX_PAISE = 100, 10_000  # ₹1 .. ₹100 per transfer


def seed(conn: psycopg.Connection, *, users: int = 1000, wallets_per_user: int = 2,
         transfers: int = 100_000, days: int = 90) -> dict:
    tag = secrets.token_hex(3)
    t0 = time.time()
    with conn.transaction():
        cur = conn.cursor()
        cur.execute("SELECT set_config('app.actor', 'seed', true)")
        cur.execute("SELECT COALESCE(max(id), 0) FROM users")
        base = cur.fetchone()[0]
        cur.execute(
            """INSERT INTO users (name, email, phone, kyc_status, created_at)
               SELECT (%(first)s::text[])[1 + (g %% array_length(%(first)s::text[], 1))] || ' ' ||
                      (%(last)s::text[])[1 + ((g / 20) %% array_length(%(last)s::text[], 1))] ||
                      CASE WHEN g >= 400 THEN ' ' || g ELSE '' END,
                      'seed' || %(tag)s || '.' || g || '@example.com',
                      '+91' || (6000000000 + %(base)s + g)::text,
                      CASE WHEN g %% 10 = 0 THEN 'pending' ELSE 'verified' END,
                      now() - make_interval(days => %(days)s + 10)
                 FROM generate_series(1, %(n)s) g
               RETURNING id""",
            {"first": FIRST, "last": LAST, "tag": tag, "base": base, "days": days, "n": users},
        )
        user_ids = [r[0] for r in cur.fetchall()]
        cur.execute(
            """INSERT INTO accounts (user_id, kind, name, created_at)
               SELECT u, 'user_wallet', CASE w WHEN 1 THEN 'main' ELSE 'savings ' || w END,
                      now() - make_interval(days => %(days)s + 5)
                 FROM unnest(%(users)s::bigint[]) u, generate_series(1, %(wpu)s) w
               RETURNING id""",
            {"users": user_ids, "wpu": wallets_per_user, "days": days},
        )
        wallet_ids = [r[0] for r in cur.fetchall()]
        cur.execute("SELECT kind, id FROM accounts WHERE user_id IS NULL")
        system = dict(cur.fetchall())
        cur.execute("SELECT COALESCE(max(id), 0) FROM transfers")
        before = cur.fetchone()[0]

        # 1. one top-up per wallet, at the start of the period
        cur.execute(
            """INSERT INTO transfers (type, status, amount, from_account_id, to_account_id, note, created_at)
               SELECT 'topup', 'completed', %(amt)s, %(cash_in)s, w, 'seed top-up',
                      now() - make_interval(days => %(days)s)
                 FROM unnest(%(wallets)s::bigint[]) w""",
            {"amt": TOPUP_PAISE, "cash_in": system["system_cash_in"], "wallets": wallet_ids, "days": days},
        )
        # 2. the rest: 90% peer transfers, 10% withdrawals, random times after the top-ups
        rest = max(transfers - len(wallet_ids), 0)
        cur.execute(
            """CREATE TEMP TABLE seed_wallets ON COMMIT DROP AS
               SELECT (ord - 1)::int AS idx, id FROM unnest(%(wallets)s::bigint[]) WITH ORDINALITY AS u(id, ord)""",
            {"wallets": wallet_ids},
        )
        cur.execute("CREATE UNIQUE INDEX ON seed_wallets (idx)")
        cur.execute(
            """WITH raw AS (
                 SELECT floor(random() * %(w)s)::int AS si,               -- source wallet index
                        1 + floor(random() * (%(w)s - 1))::int AS off,    -- step to a different wallet
                        random() < 0.9 AS is_p2p,
                        %(min)s + floor(random() * (%(max)s - %(min)s))::bigint AS amount,
                        now() - make_interval(secs => random() * (%(days)s * 86400 - 3600)) AS at
                   FROM generate_series(1, %(n)s) g)
               INSERT INTO transfers (type, status, amount, from_account_id, to_account_id, note, created_at)
               SELECT CASE WHEN r.is_p2p THEN 'p2p' ELSE 'withdrawal' END, 'completed', r.amount, s.id,
                      CASE WHEN r.is_p2p THEN d.id ELSE %(cash_out)s END,
                      CASE WHEN r.is_p2p THEN 'seed payment' ELSE 'seed withdrawal' END, r.at
                 FROM raw r
                 JOIN seed_wallets s ON s.idx = r.si
                 JOIN seed_wallets d ON d.idx = (r.si + r.off) %% %(w)s
                ORDER BY r.at""",
            {"w": len(wallet_ids), "min": MIN_PAISE, "max": MAX_PAISE, "days": days, "n": rest,
             "cash_out": system["system_cash_out"]},
        )
        # 3. both legs of every new transfer, in ONE statement (the balance trigger checks it)
        cur.execute(
            """INSERT INTO ledger_entries (transfer_id, account_id, direction, amount, created_at)
               SELECT id, from_account_id, 'debit', amount, created_at FROM transfers WHERE id > %(b)s
               UNION ALL
               SELECT id, to_account_id, 'credit', amount, created_at FROM transfers WHERE id > %(b)s""",
            {"b": before},
        )
        # 4. stored balances from the new entries
        cur.execute(
            """UPDATE accounts a SET balance = a.balance + s.net
                 FROM (SELECT account_id,
                              SUM(CASE WHEN direction = 'credit' THEN amount ELSE -amount END) AS net
                         FROM ledger_entries e WHERE e.transfer_id > %(b)s GROUP BY account_id) s
                WHERE a.id = s.account_id""",
            {"b": before},
        )
        cur.execute("SELECT count(*) FROM transfers WHERE id > %s", (before,))
        n_transfers = cur.fetchone()[0]
    with conn.cursor() as cur:
        cur.execute("ANALYZE")
    return {"users": len(user_ids), "wallets": len(wallet_ids), "transfers": n_transfers,
            "ledger_entries": n_transfers * 2, "seconds": round(time.time() - t0, 1),
            "user_ids": user_ids, "wallet_ids": wallet_ids}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--users", type=int, default=1000)
    ap.add_argument("--wallets-per-user", type=int, default=2)
    ap.add_argument("--transfers", type=int, default=100_000)
    args = ap.parse_args()
    migrate()
    with psycopg.connect(config.database_url(), autocommit=True) as conn:
        out = seed(conn, users=args.users, wallets_per_user=args.wallets_per_user, transfers=args.transfers)
    out.pop("user_ids"), out.pop("wallet_ids")
    print(out)


if __name__ == "__main__":
    main()
