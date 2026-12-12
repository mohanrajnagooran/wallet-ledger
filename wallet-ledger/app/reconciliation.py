"""Milestone 4: check the books.

All checks run in ONE Repeatable Read transaction, so every query sees the
same snapshot: transfers committed while the job runs cannot make one check
disagree with another. The job reports problems; it never fixes them.

Only one run at a time: the run starts with SELECT ... FOR UPDATE NOWAIT on
its job_locks row. If another run holds it, we exit immediately.

Root causes vs symptoms
-----------------------
One bad ledger row shows up in several places: its transfer no longer
balances, the global totals no longer balance, and the stored balance of its
account no longer matches the entries. Reporting all of those would bury the
real problem. So the checks run in order, and later checks first correct for
problems already reported:

  1. everything balances     -> reported only if NOT explained by check 2/5
  2. every transfer balances -> one issue per broken transfer
  3. stored balances right   -> compares the stored balance with the entries,
                                after replacing the entries of broken transfers
                                with what the transfer header says they should be
  4. no overdrafts           -> same corrected balance, user wallets only
  5. nothing orphaned        -> money transfers with no entries, entries with no
                                transfer, held/rejected transfers that have entries

Each corrupted row is therefore reported exactly once, at its root.
Explained symptoms are still counted in the run's `counts`.
"""
from datetime import datetime, timezone

import psycopg
from psycopg.types.json import Jsonb

from . import db

# --- check 1 --------------------------------------------------------------
SQL_GLOBAL = """
SELECT COALESCE(SUM(amount) FILTER (WHERE direction = 'debit'), 0)::bigint  AS debits,
       COALESCE(SUM(amount) FILTER (WHERE direction = 'credit'), 0)::bigint AS credits,
       count(*) AS entries
  FROM ledger_entries
"""

# --- check 2 --------------------------------------------------------------
# Debits must equal credits, and both must equal the transfer's amount.
SQL_UNBALANCED_TRANSFERS = """
SELECT e.transfer_id,
       SUM(CASE WHEN e.direction = 'debit'  THEN e.amount ELSE 0 END)::bigint AS debits,
       SUM(CASE WHEN e.direction = 'credit' THEN e.amount ELSE 0 END)::bigint AS credits,
       MAX(t.amount) AS transfer_amount
  FROM ledger_entries e
  JOIN transfers t ON t.id = e.transfer_id
 GROUP BY e.transfer_id
HAVING SUM(CASE WHEN e.direction = 'debit' THEN e.amount ELSE 0 END)
       <> SUM(CASE WHEN e.direction = 'credit' THEN e.amount ELSE 0 END)
    OR SUM(CASE WHEN e.direction = 'debit' THEN e.amount ELSE 0 END) <> MAX(t.amount)
"""

# --- check 5 --------------------------------------------------------------
SQL_TRANSFERS_WITHOUT_ENTRIES = """
SELECT t.id, t.amount, t.status
  FROM transfers t
 WHERE t.status IN ('completed', 'reversed')
   AND NOT EXISTS (SELECT 1 FROM ledger_entries e WHERE e.transfer_id = t.id)
"""
SQL_ENTRIES_WITHOUT_TRANSFER = """
SELECT e.id, e.transfer_id, e.account_id, e.direction, e.amount
  FROM ledger_entries e
 WHERE NOT EXISTS (SELECT 1 FROM transfers t WHERE t.id = e.transfer_id)
"""
SQL_NON_MONEY_TRANSFERS_WITH_ENTRIES = """
SELECT DISTINCT t.id, t.status
  FROM transfers t
  JOIN ledger_entries e ON e.transfer_id = t.id
 WHERE t.status IN ('held', 'rejected')
"""

# --- checks 3 + 4 -----------------------------------------------------------
# computed  = balance from all ledger entries
# corrected = computed, with the entries of "broken" transfers swapped for the
#             legs their transfer header says they should have.
SQL_ACCOUNT_BALANCES = """
WITH broken(transfer_id) AS (SELECT unnest(%(broken)s::bigint[])),
computed AS (
    SELECT account_id,
           SUM(CASE WHEN direction = 'credit' THEN amount ELSE -amount END) AS bal
      FROM ledger_entries
     GROUP BY account_id
),
broken_actual AS (
    SELECT e.account_id,
           SUM(CASE WHEN e.direction = 'credit' THEN e.amount ELSE -e.amount END) AS net
      FROM ledger_entries e
     WHERE e.transfer_id IN (SELECT transfer_id FROM broken)
     GROUP BY e.account_id
),
broken_expected AS (
    SELECT account_id, SUM(net) AS net FROM (
        SELECT t.to_account_id AS account_id, t.amount AS net
          FROM transfers t
         WHERE t.id IN (SELECT transfer_id FROM broken) AND t.status IN ('completed', 'reversed')
        UNION ALL
        SELECT t.from_account_id, -t.amount
          FROM transfers t
         WHERE t.id IN (SELECT transfer_id FROM broken) AND t.status IN ('completed', 'reversed')
    ) legs GROUP BY account_id
)
SELECT a.id, a.kind, a.balance AS stored,
       COALESCE(c.bal, 0)::bigint AS computed,
       (COALESCE(c.bal, 0) - COALESCE(ba.net, 0) + COALESCE(be.net, 0))::bigint AS corrected
  FROM accounts a
  LEFT JOIN computed        c  ON c.account_id  = a.id
  LEFT JOIN broken_actual   ba ON ba.account_id = a.id
  LEFT JOIN broken_expected be ON be.account_id = a.id
 WHERE a.balance <> COALESCE(c.bal, 0)
    OR COALESCE(c.bal, 0) < 0
    OR COALESCE(c.bal, 0) - COALESCE(ba.net, 0) + COALESCE(be.net, 0) < 0
"""

CHECKS = {
    "SQL_GLOBAL": SQL_GLOBAL,
    "SQL_UNBALANCED_TRANSFERS": SQL_UNBALANCED_TRANSFERS,
    "SQL_TRANSFERS_WITHOUT_ENTRIES": SQL_TRANSFERS_WITHOUT_ENTRIES,
    "SQL_ENTRIES_WITHOUT_TRANSFER": SQL_ENTRIES_WITHOUT_TRANSFER,
    "SQL_NON_MONEY_TRANSFERS_WITH_ENTRIES": SQL_NON_MONEY_TRANSFERS_WITH_ENTRIES,
    "SQL_ACCOUNT_BALANCES": SQL_ACCOUNT_BALANCES,
}


class AlreadyRunning(Exception):
    pass


def run_reconciliation(triggered_by: str = "manual") -> dict:
    started = datetime.now(timezone.utc)
    with db.connection() as conn:
        try:
            with conn.transaction():
                cur = conn.cursor()
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                try:
                    cur.execute("SELECT id FROM job_locks WHERE job_name = 'reconciliation' FOR UPDATE NOWAIT")
                except psycopg.errors.LockNotAvailable:
                    raise AlreadyRunning() from None
                issues, counts = _checks(cur)
                status = "mismatch" if issues else "ok"
                cur.execute(
                    """INSERT INTO reconciliation_runs (started_at, finished_at, status, triggered_by, counts)
                       VALUES (%s, clock_timestamp(), %s, %s, %s) RETURNING id""",
                    (started, status, triggered_by, Jsonb(counts)),
                )
                run_id = cur.fetchone()["id"]
                for i in issues:
                    cur.execute(
                        """INSERT INTO reconciliation_issues
                               (run_id, check_name, entity_type, entity_id, expected, actual, details)
                           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                        (run_id, i["check"], i["entity_type"], i["entity_id"], i["expected"],
                         i["actual"], Jsonb(i.get("details", {}))),
                    )
                cur.execute("UPDATE job_locks SET last_started_at = %s, last_finished_at = clock_timestamp() "
                            "WHERE job_name = 'reconciliation'", (started,))
        except AlreadyRunning:
            raise
        except Exception as exc:  # record the failure in its own transaction
            with conn.transaction():
                conn.execute(
                    """INSERT INTO reconciliation_runs (started_at, finished_at, status, triggered_by, error)
                       VALUES (%s, clock_timestamp(), 'failed', %s, %s)""",
                    (started, triggered_by, repr(exc)),
                )
            raise
    return {"run_id": run_id, "status": status, "counts": counts, "issues": issues}


def _issue(check, entity_type, entity_id, expected, actual, **details):
    return {"check": check, "entity_type": entity_type, "entity_id": entity_id,
            "expected": expected, "actual": actual, "details": details}


def _checks(cur) -> tuple[list[dict], dict]:
    issues: list[dict] = []
    counts: dict = {}

    # 2. every transfer balances
    cur.execute(SQL_UNBALANCED_TRANSFERS)
    unbalanced = cur.fetchall()
    for r in unbalanced:
        issues.append(_issue("transfer_balances", "transfer", r["transfer_id"], r["debits"], r["credits"],
                             debits=r["debits"], credits=r["credits"], transfer_amount=r["transfer_amount"]))

    # 5. nothing orphaned
    cur.execute(SQL_TRANSFERS_WITHOUT_ENTRIES)
    no_entries = cur.fetchall()
    for r in no_entries:
        issues.append(_issue("transfer_has_entries", "transfer", r["id"], 2, 0,
                             status=r["status"], amount=r["amount"]))
    cur.execute(SQL_ENTRIES_WITHOUT_TRANSFER)
    orphan_entries = cur.fetchall()
    for r in orphan_entries:
        issues.append(_issue("entry_has_transfer", "ledger_entry", r["id"], None, None,
                             missing_transfer_id=r["transfer_id"], account_id=r["account_id"],
                             direction=r["direction"], amount=r["amount"]))
    cur.execute(SQL_NON_MONEY_TRANSFERS_WITH_ENTRIES)
    stray = cur.fetchall()
    for r in stray:
        issues.append(_issue("held_or_rejected_has_no_entries", "transfer", r["id"], 0, None, status=r["status"]))

    broken = sorted({r["transfer_id"] for r in unbalanced} | {r["id"] for r in no_entries}
                    | {r["transfer_id"] for r in orphan_entries} | {r["id"] for r in stray})

    # 1. everything balances (global)
    cur.execute(SQL_GLOBAL)
    g = cur.fetchone()
    global_diff = g["debits"] - g["credits"]
    explained_diff = sum(r["debits"] - r["credits"] for r in unbalanced) + sum(
        (r["amount"] if r["direction"] == "debit" else -r["amount"]) for r in orphan_entries)
    counts["global"] = {"debits": g["debits"], "credits": g["credits"], "balanced": global_diff == 0,
                        "explained_by_transfer_checks": global_diff != 0 and global_diff == explained_diff}
    if global_diff != explained_diff:
        issues.append(_issue("ledger_balances", "ledger", None, g["debits"], g["credits"],
                             unexplained_difference=global_diff - explained_diff))

    # 3 + 4. stored balances, overdrafts
    cur.execute(SQL_ACCOUNT_BALANCES, {"broken": broken})
    explained = 0
    for r in cur.fetchall():
        if r["stored"] != r["computed"]:
            if r["stored"] != r["corrected"]:
                issues.append(_issue("stored_balance_matches", "account", r["id"], r["corrected"], r["stored"],
                                     computed_from_entries=r["computed"], stored=r["stored"]))
            else:
                explained += 1
        if r["kind"] == "user_wallet" and r["corrected"] < 0:
            issues.append(_issue("no_overdraft", "account", r["id"], 0, r["corrected"]))

    cur.execute("SELECT (SELECT count(*) FROM transfers) AS transfers, (SELECT count(*) FROM accounts) AS accounts")
    sizes = cur.fetchone()
    counts.update(entries_checked=g["entries"], transfers_checked=sizes["transfers"],
                  accounts_checked=sizes["accounts"], issues=len(issues),
                  balance_mismatches_explained_by_broken_transfers=explained)
    return issues, counts


def get_run(cur, run_id: int) -> dict | None:
    cur.execute("SELECT * FROM reconciliation_runs WHERE id = %s", (run_id,))
    run = cur.fetchone()
    if run is None:
        return None
    cur.execute("""SELECT check_name, entity_type, entity_id, expected, actual, details
                     FROM reconciliation_issues WHERE run_id = %s ORDER BY id""", (run_id,))
    run["issues"] = cur.fetchall()
    for k in ("started_at", "finished_at"):
        if run[k]:
            run[k] = run[k].isoformat()
    return run
