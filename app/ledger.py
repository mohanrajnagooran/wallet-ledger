"""The money path.

Every function here takes a cursor that is ALREADY inside a transaction
(Read Committed, opened by app/idempotency.py). Nothing here commits; if
anything raises, the caller's transaction rolls back and no money moves.

The pattern for every money movement:
  1. Lock every account involved with SELECT ... FOR UPDATE,
     one row at a time, in ascending account id order (no deadlocks).
  2. Re-read the balance from the locked row and reject if it is too low.
  3. Insert the transfer, then BOTH ledger legs in ONE INSERT statement
     (a statement trigger refuses unbalanced legs), then update stored balances.
  4. Return. The caller commits.
"""
from datetime import datetime

from . import config, risk
from .errors import ApiError, insufficient_funds, not_found

TRANSFER_COLUMNS = (
    "id, type, status, amount, from_account_id, to_account_id, "
    "reverses_transfer_id, parent_transfer_id, note, created_at"
)


# ---------------------------------------------------------------------------
# building blocks
# ---------------------------------------------------------------------------
def lock_accounts(cur, account_ids) -> dict[int, dict]:
    """Take row locks on accounts in ascending id order.

    If transfer X locked A then B while transfer Y locked B then A, each would
    wait for the other forever. Always locking in id order makes that cycle
    impossible. Missing ids are simply absent from the result.
    """
    locked: dict[int, dict] = {}
    for account_id in sorted(set(account_ids)):
        cur.execute(
            "SELECT id, kind, user_id, balance FROM accounts WHERE id = %s FOR UPDATE",
            (account_id,),
        )
        row = cur.fetchone()
        if row is not None:
            locked[account_id] = row
    return locked


def system_account_id(cur, kind: str) -> int:
    cur.execute("SELECT id FROM accounts WHERE kind = %s AND user_id IS NULL", (kind,))
    return cur.fetchone()["id"]


def require_wallet(accounts: dict, account_id: int) -> dict:
    acct = accounts.get(account_id)
    if acct is None or acct["kind"] != "user_wallet":
        raise not_found("wallet", account_id)
    return acct


def require_funds(account: dict, needed: int) -> None:
    """Called with the row lock held, so the balance cannot change under us."""
    if account["kind"] == "user_wallet" and account["balance"] < needed:
        raise insufficient_funds(account["id"], account["balance"], needed)


def insert_transfer(cur, *, type, status, amount, from_id, to_id, note=None,
                    reverses=None, parent=None, at: datetime | None = None) -> dict:
    cur.execute(
        f"""INSERT INTO transfers (type, status, amount, from_account_id, to_account_id,
                                   reverses_transfer_id, parent_transfer_id, note, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s, now()))
            RETURNING {TRANSFER_COLUMNS}""",
        (type, status, amount, from_id, to_id, reverses, parent, note, at),
    )
    return cur.fetchone()


def post_entries(cur, transfer: dict, at: datetime | None = None) -> None:
    """Write the debit and the credit in one statement, then move the cached balances."""
    cur.execute(
        """INSERT INTO ledger_entries (transfer_id, account_id, direction, amount, created_at)
           VALUES (%(t)s, %(src)s, 'debit',  %(amt)s, COALESCE(%(at)s, now())),
                  (%(t)s, %(dst)s, 'credit', %(amt)s, COALESCE(%(at)s, now()))""",
        {"t": transfer["id"], "src": transfer["from_account_id"],
         "dst": transfer["to_account_id"], "amt": transfer["amount"], "at": at},
    )
    cur.execute("UPDATE accounts SET balance = balance - %s WHERE id = %s",
                (transfer["amount"], transfer["from_account_id"]))
    cur.execute("UPDATE accounts SET balance = balance + %s WHERE id = %s",
                (transfer["amount"], transfer["to_account_id"]))


def set_reason(cur, reason: str | None) -> None:
    """Picked up by the status-history trigger for this transaction only."""
    cur.execute("SELECT set_config('app.reason', %s, true)", (reason or "",))


def transfer_json(t: dict, **extra) -> dict:
    out = {
        "transfer_id": t["id"],
        "type": t["type"],
        "status": t["status"],
        "amount": t["amount"],
        "currency": "INR",
        "from_account_id": t["from_account_id"],
        "to_account_id": t["to_account_id"],
        "note": t["note"],
        "created_at": t["created_at"].isoformat(),
    }
    if t.get("reverses_transfer_id"):
        out["reverses_transfer_id"] = t["reverses_transfer_id"]
    if t.get("parent_transfer_id"):
        out["parent_transfer_id"] = t["parent_transfer_id"]
    out.update(extra)
    return out


# ---------------------------------------------------------------------------
# operations
# ---------------------------------------------------------------------------
def topup(cur, *, wallet_id: int, amount: int, note=None, at=None) -> tuple[int, dict, int]:
    """Cash-in account -> wallet."""
    cash_in = system_account_id(cur, "system_cash_in")
    accounts = lock_accounts(cur, [wallet_id, cash_in])
    require_wallet(accounts, wallet_id)
    t = insert_transfer(cur, type="topup", status="completed", amount=amount,
                        from_id=cash_in, to_id=wallet_id, note=note, at=at)
    post_entries(cur, t, at)
    return 201, transfer_json(t), t["id"]


def p2p(cur, *, from_wallet_id: int, to_wallet_id: int, amount: int, note=None, at=None) -> tuple[int, dict, int]:
    """Wallet -> wallet. Fraud rules run here, inside the transaction, before commit."""
    if from_wallet_id == to_wallet_id:
        raise ApiError(422, "SAME_WALLET", "from_wallet_id and to_wallet_id must differ")
    accounts = lock_accounts(cur, [from_wallet_id, to_wallet_id])
    src = require_wallet(accounts, from_wallet_id)
    require_wallet(accounts, to_wallet_id)
    require_funds(src, amount)

    # The source wallet is locked, so no other transfer from it can slip in
    # between these rule queries and our insert: velocity counts are exact.
    fired = risk.evaluate(cur, from_id=from_wallet_id, to_id=to_wallet_id, amount=amount, at=at)
    held = any(f["action"] == "hold" for f in fired)

    t = insert_transfer(cur, type="p2p", status="held" if held else "completed", amount=amount,
                        from_id=from_wallet_id, to_id=to_wallet_id, note=note, at=at)
    if not held:
        post_entries(cur, t, at)          # a held transfer moves no money
    risk.record_flags(cur, t["id"], fired)
    flags = [{"rule": f["code"], "action": f["action"]} for f in fired]
    return (202 if held else 201), transfer_json(t, flags=flags), t["id"]


def withdraw(cur, *, wallet_id: int, amount: int, note=None, at=None) -> tuple[int, dict, int]:
    """Wallet -> cash-out account, plus an optional fee transfer wallet -> revenue."""
    fee = config.withdrawal_fee_paise()
    cash_out = system_account_id(cur, "system_cash_out")
    involved = [wallet_id, cash_out]
    revenue = None
    if fee > 0:
        revenue = system_account_id(cur, "system_revenue")
        involved.append(revenue)
    accounts = lock_accounts(cur, involved)
    wallet = require_wallet(accounts, wallet_id)
    require_funds(wallet, amount + fee)

    t = insert_transfer(cur, type="withdrawal", status="completed", amount=amount,
                        from_id=wallet_id, to_id=cash_out, note=note, at=at)
    post_entries(cur, t, at)
    extra = {}
    if fee > 0:
        f = insert_transfer(cur, type="fee", status="completed", amount=fee,
                            from_id=wallet_id, to_id=revenue, parent=t["id"],
                            note=f"withdrawal fee for transfer {t['id']}", at=at)
        post_entries(cur, f, at)
        extra = {"fee": {"transfer_id": f["id"], "amount": fee}}
    return 201, transfer_json(t, **extra), t["id"]


def reverse(cur, *, transfer_id: int, reason: str | None) -> tuple[int, dict, int]:
    """Undo a completed transfer with a NEW transfer that points at it.
    Ledger entries are never edited."""
    cur.execute(f"SELECT {TRANSFER_COLUMNS} FROM transfers WHERE id = %s FOR UPDATE", (transfer_id,))
    original = cur.fetchone()
    if original is None:
        raise not_found("transfer", transfer_id)
    if original["type"] == "reversal":
        raise ApiError(409, "CANNOT_REVERSE_REVERSAL", "a reversal cannot itself be reversed")
    if original["status"] == "reversed":
        raise ApiError(409, "ALREADY_REVERSED", f"transfer {transfer_id} is already reversed")
    if original["status"] != "completed":
        raise ApiError(409, "NOT_COMPLETED",
                       f"transfer {transfer_id} is {original['status']}; only completed transfers can be reversed")

    # Money goes back: the original recipient is debited.
    accounts = lock_accounts(cur, [original["from_account_id"], original["to_account_id"]])
    require_funds(accounts[original["to_account_id"]], original["amount"])

    set_reason(cur, reason)
    rev = insert_transfer(cur, type="reversal", status="completed", amount=original["amount"],
                          from_id=original["to_account_id"], to_id=original["from_account_id"],
                          reverses=original["id"], note=reason)
    post_entries(cur, rev)
    cur.execute("UPDATE transfers SET status = 'reversed' WHERE id = %s", (original["id"],))
    return 201, transfer_json(rev), rev["id"]


def release(cur, *, transfer_id: int, reason: str | None) -> tuple[int, dict, int]:
    """Admin releases a held transfer: money moves now, after re-checking funds."""
    cur.execute(f"SELECT {TRANSFER_COLUMNS} FROM transfers WHERE id = %s FOR UPDATE", (transfer_id,))
    t = cur.fetchone()
    if t is None:
        raise not_found("transfer", transfer_id)
    if t["status"] != "held":
        raise ApiError(409, "NOT_HELD", f"transfer {transfer_id} is {t['status']}, not held")
    accounts = lock_accounts(cur, [t["from_account_id"], t["to_account_id"]])
    require_funds(accounts[t["from_account_id"]], t["amount"])
    set_reason(cur, reason)
    cur.execute(f"UPDATE transfers SET status = 'completed' WHERE id = %s RETURNING {TRANSFER_COLUMNS}",
                (transfer_id,))
    t = cur.fetchone()
    post_entries(cur, t)
    return 200, transfer_json(t), t["id"]


def reject(cur, *, transfer_id: int, reason: str | None) -> tuple[int, dict, int]:
    cur.execute(f"SELECT {TRANSFER_COLUMNS} FROM transfers WHERE id = %s FOR UPDATE", (transfer_id,))
    t = cur.fetchone()
    if t is None:
        raise not_found("transfer", transfer_id)
    if t["status"] != "held":
        raise ApiError(409, "NOT_HELD", f"transfer {transfer_id} is {t['status']}, not held")
    set_reason(cur, reason)
    cur.execute(f"UPDATE transfers SET status = 'rejected' WHERE id = %s RETURNING {TRANSFER_COLUMNS}",
                (transfer_id,))
    t = cur.fetchone()
    return 200, transfer_json(t), t["id"]
