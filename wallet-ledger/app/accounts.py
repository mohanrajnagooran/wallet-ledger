"""Users, wallets, balances, statements, transfer lookups."""
import base64
from datetime import datetime

import psycopg

from .errors import ApiError, not_found


# ---------------------------------------------------------------------------
# writes (run inside idempotency.run)
# ---------------------------------------------------------------------------
def create_user(cur, *, name, email, phone, kyc_status) -> tuple[int, dict, None]:
    try:
        with cur.connection.transaction():
            cur.execute(
                """INSERT INTO users (name, email, phone, kyc_status) VALUES (%s, %s, %s, %s)
                   RETURNING id, name, email, phone, kyc_status, created_at""",
                (name, email, phone, kyc_status),
            )
    except psycopg.errors.UniqueViolation:
        raise ApiError(409, "USER_EXISTS", "a user with this email or phone already exists") from None
    u = cur.fetchone()
    u["user_id"] = u.pop("id")
    u["created_at"] = u["created_at"].isoformat()
    return 201, u, None


def create_wallet(cur, *, user_id, name) -> tuple[int, dict, None]:
    try:
        with cur.connection.transaction():
            cur.execute(
                """INSERT INTO accounts (user_id, kind, name) VALUES (%s, 'user_wallet', %s)
                   RETURNING id, user_id, name, currency, balance, created_at""",
                (user_id, name),
            )
    except psycopg.errors.UniqueViolation:
        raise ApiError(409, "WALLET_EXISTS", f"user {user_id} already has a wallet named {name!r}") from None
    w = cur.fetchone()
    w["wallet_id"] = w.pop("id")
    w["currency"] = w["currency"].strip()
    w["created_at"] = w["created_at"].isoformat()
    return 201, w, None


# ---------------------------------------------------------------------------
# lookups
# ---------------------------------------------------------------------------
def user_exists(cur, user_id: int) -> bool:
    cur.execute("SELECT 1 FROM users WHERE id = %s", (user_id,))
    return cur.fetchone() is not None


def wallet_owner(cur, wallet_id: int) -> int:
    """Owner of a user wallet, used as the idempotency scope. 404 if not a wallet."""
    cur.execute("SELECT user_id FROM accounts WHERE id = %s AND kind = 'user_wallet'", (wallet_id,))
    row = cur.fetchone()
    if row is None:
        raise not_found("wallet", wallet_id)
    return row["user_id"]


def get_balance(cur, wallet_id: int) -> dict:
    cur.execute(
        "SELECT id, user_id, name, balance, currency FROM accounts WHERE id = %s AND kind = 'user_wallet'",
        (wallet_id,),
    )
    w = cur.fetchone()
    if w is None:
        raise not_found("wallet", wallet_id)
    return {"wallet_id": w["id"], "user_id": w["user_id"], "name": w["name"],
            "balance": w["balance"], "currency": w["currency"].strip()}


STATEMENT_SELECT = """
SELECT e.id AS entry_id, e.transfer_id, e.direction, e.amount, e.created_at,
       t.type, t.status AS transfer_status, t.note,
       cp.id AS counterparty_account_id, cp.kind AS counterparty_kind,
       COALESCE(cu.name, cp.name) AS counterparty_name
  FROM ledger_entries e
  JOIN transfers t ON t.id = e.transfer_id
  JOIN accounts cp ON cp.id = CASE WHEN e.direction = 'debit' THEN t.to_account_id ELSE t.from_account_id END
  LEFT JOIN users cu ON cu.id = cp.user_id
 WHERE e.account_id = %(wallet)s
"""


def encode_cursor(created_at: datetime, entry_id: int) -> str:
    return base64.urlsafe_b64encode(f"{created_at.isoformat()}|{entry_id}".encode()).decode()


def decode_cursor(raw: str) -> tuple[datetime, int]:
    try:
        ts, ident = base64.urlsafe_b64decode(raw.encode()).decode().split("|")
        return datetime.fromisoformat(ts), int(ident)
    except Exception:
        raise ApiError(400, "INVALID_CURSOR", "cursor is not valid") from None


def get_statement(cur, wallet_id: int, *, limit: int, offset: int | None, cursor: str | None) -> dict:
    get_balance(cur, wallet_id)  # 404 if missing
    params = {"wallet": wallet_id, "limit": limit}
    if cursor:
        # Keyset pagination: jump straight to the position in the index.
        ts, ident = decode_cursor(cursor)
        params.update(ts=ts, ident=ident)
        sql = STATEMENT_SELECT + """
           AND (e.created_at, e.id) < (%(ts)s, %(ident)s)
         ORDER BY e.created_at DESC, e.id DESC
         LIMIT %(limit)s"""
    else:
        # Offset pagination, as the brief asks. Postgres still walks and
        # throws away `offset` rows, so deep pages get slow (see README).
        params["offset"] = offset or 0
        sql = STATEMENT_SELECT + """
         ORDER BY e.created_at DESC, e.id DESC
         LIMIT %(limit)s OFFSET %(offset)s"""
    cur.execute(sql, params)
    rows = cur.fetchall()
    entries = [{**r, "created_at": r["created_at"].isoformat()} for r in rows]
    out = {"wallet_id": wallet_id, "entries": entries, "limit": limit}
    if len(rows) == limit:
        out["next_cursor"] = encode_cursor(rows[-1]["created_at"], rows[-1]["entry_id"])
        if not cursor:
            out["next_offset"] = (offset or 0) + limit
    return out


def get_transfer(cur, transfer_id: int) -> dict:
    cur.execute(
        """SELECT id, type, status, amount, from_account_id, to_account_id, reverses_transfer_id,
                  parent_transfer_id, note, created_at
             FROM transfers WHERE id = %s""",
        (transfer_id,),
    )
    t = cur.fetchone()
    if t is None:
        raise not_found("transfer", transfer_id)
    cur.execute("SELECT id, account_id, direction, amount, created_at FROM ledger_entries "
                "WHERE transfer_id = %s ORDER BY id", (transfer_id,))
    entries = cur.fetchall()
    cur.execute("SELECT from_status, to_status, changed_by, reason, changed_at FROM transfer_status_history "
                "WHERE transfer_id = %s ORDER BY changed_at, id", (transfer_id,))
    history = cur.fetchall()
    cur.execute("SELECT id FROM transfers WHERE reverses_transfer_id = %s", (transfer_id,))
    reversed_by = cur.fetchone()
    cur.execute("SELECT rule_code, action, details, llm_label, llm_explanation FROM risk_flags "
                "WHERE transfer_id = %s ORDER BY id", (transfer_id,))
    flags = cur.fetchall()

    def iso(rows, col):
        return [{**r, col: r[col].isoformat()} for r in rows]

    return {
        "transfer_id": t["id"], "type": t["type"], "status": t["status"], "amount": t["amount"],
        "currency": "INR", "from_account_id": t["from_account_id"], "to_account_id": t["to_account_id"],
        "reverses_transfer_id": t["reverses_transfer_id"], "parent_transfer_id": t["parent_transfer_id"],
        "reversed_by_transfer_id": reversed_by["id"] if reversed_by else None,
        "note": t["note"], "created_at": t["created_at"].isoformat(),
        "entries": iso(entries, "created_at"),
        "status_history": iso(history, "changed_at"),
        "risk_flags": flags,
    }
