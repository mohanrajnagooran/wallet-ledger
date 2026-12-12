"""Fraud rules (Milestone 5, Part A).

Each rule is one query that runs inside the transfer transaction, after the
source wallet is locked and before commit. Thresholds come from risk_rules.

Index that keeps each rule fast:
  velocity         -> transfers_from_time_idx (from_account_id, created_at)
  amount_spike     -> transfers_from_time_idx (from_account_id, created_at)
  new_payee_large  -> transfers_from_to_idx   (from_account_id, to_account_id)
"""
from decimal import Decimal

from psycopg.types.json import Jsonb

MONEY_STATUSES = ("completed", "reversed")


def load_rules(cur) -> list[dict]:
    cur.execute("SELECT code, action, params, description FROM risk_rules WHERE enabled ORDER BY id")
    return cur.fetchall()


def evaluate(cur, *, from_id: int, to_id: int, amount: int, at=None) -> list[dict]:
    fired = []
    for rule in load_rules(cur):
        check = RULES.get(rule["code"])
        if check is None:
            continue  # unknown rule code in the table: ignore rather than block payments
        details = check(cur, rule["params"], from_id, to_id, amount, at)
        if details is not None:
            fired.append({"code": rule["code"], "action": rule["action"], "details": details})
    return fired


def record_flags(cur, transfer_id: int, fired: list[dict]) -> None:
    for f in fired:
        cur.execute(
            "INSERT INTO risk_flags (transfer_id, rule_code, action, details) VALUES (%s, %s, %s, %s)",
            (transfer_id, f["code"], f["action"], Jsonb(f["details"])),
        )


def _velocity(cur, p, from_id, to_id, amount, at):
    cur.execute(
        """SELECT count(*) AS n FROM transfers
            WHERE from_account_id = %s AND type = 'p2p'
              AND status IN ('completed', 'held', 'reversed')
              AND created_at > COALESCE(%s, now()) - make_interval(secs => %s)""",
        (from_id, at, p["window_seconds"]),
    )
    n = cur.fetchone()["n"] + 1  # including this one
    if n > p["max_count"]:
        return {"outgoing_in_window": n, "max_count": p["max_count"], "window_seconds": p["window_seconds"]}
    return None


def _amount_spike(cur, p, from_id, to_id, amount, at):
    cur.execute(
        """SELECT count(*) AS n, avg(amount) AS avg FROM transfers
            WHERE from_account_id = %s AND type = 'p2p' AND status IN ('completed', 'reversed')
              AND created_at > COALESCE(%s, now()) - make_interval(days => %s)""",
        (from_id, at, p["lookback_days"]),
    )
    row = cur.fetchone()
    if row["n"] and row["n"] >= p.get("min_history", 1) and Decimal(amount) > Decimal(str(p["multiplier"])) * row["avg"]:
        return {"amount": amount, "average": int(row["avg"]), "multiplier": p["multiplier"],
                "lookback_days": p["lookback_days"]}
    return None


def _new_payee_large(cur, p, from_id, to_id, amount, at):
    if amount <= p["min_amount"]:
        return None
    cur.execute(
        """SELECT EXISTS (SELECT 1 FROM transfers
                           WHERE from_account_id = %s AND to_account_id = %s
                             AND type = 'p2p' AND status IN ('completed', 'reversed')) AS seen""",
        (from_id, to_id),
    )
    if not cur.fetchone()["seen"]:
        return {"amount": amount, "min_amount": p["min_amount"], "first_transfer_to": to_id}
    return None


RULES = {"velocity": _velocity, "amount_spike": _amount_spike, "new_payee_large": _new_payee_large}
