"""Milestone 3: never charge twice.

    BEGIN                                   (Read Committed)
      INSERT idempotency key  ── unique (user_id, key) ──┐
      SAVEPOINT                                          │ if the key exists:
        do the work (lock rows, move money)              │   ROLLBACK, then
      on a business error: ROLLBACK TO SAVEPOINT         │   same body + done  -> saved response
      UPDATE key row with the response                   │   same body + busy  -> 409
    COMMIT                                               │   different body    -> 422
                                                         ┘
The unique constraint does the hard part: if two identical requests arrive at
the same instant, the second INSERT waits for the first transaction, then sees
its committed row. If it waits longer than KEY_WAIT, we answer 409 so the
client retries shortly instead of holding a connection.

Business errors (insufficient funds, wallet not found, ...) are saved too, so a
retry with the same key gets the same answer. Unexpected errors (500) roll the
whole transaction back, key included, so the client can safely retry.
"""
import hashlib
import json
import uuid
from typing import Callable

import psycopg
from psycopg.types.json import Jsonb

from . import db
from .errors import ApiError

KEY_WAIT = "2s"

Work = Callable[[psycopg.Cursor], tuple[int, dict, int | None]]


def parse_key(raw: str | None) -> uuid.UUID:
    if not raw:
        raise ApiError(400, "IDEMPOTENCY_KEY_REQUIRED", "every POST needs an Idempotency-Key header (a UUID)")
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise ApiError(400, "IDEMPOTENCY_KEY_INVALID", "Idempotency-Key must be a UUID") from None


def request_hash(endpoint: str, body: dict) -> str:
    canonical = json.dumps({"endpoint": endpoint, "body": body}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def run(*, scope_user_id: int | None, key: uuid.UUID, endpoint: str, body: dict,
        actor: str, request_id: str, work: Work) -> tuple[int, dict]:
    h = request_hash(endpoint, body)
    with db.connection() as conn:
        try:
            with conn.transaction():                                   # BEGIN
                cur = conn.cursor()
                cur.execute("SELECT set_config('app.actor', %s, true)", (actor,))

                # 1. Claim the key first. Waits if another transaction holds it.
                cur.execute(f"SET LOCAL lock_timeout = '{KEY_WAIT}'")
                cur.execute(
                    """INSERT INTO idempotency_keys (user_id, key, endpoint, request_hash)
                       VALUES (%s, %s, %s, %s)
                       ON CONFLICT ON CONSTRAINT idempotency_keys_user_key_uq DO NOTHING
                       RETURNING id""",
                    (scope_user_id, key, endpoint, h),
                )
                claimed = cur.fetchone()
                cur.execute("SET LOCAL lock_timeout = 0")

                if claimed is None:
                    existing = _load(cur, scope_user_id, key)
                    raise _Replay(existing)                            # -> ROLLBACK

                # 2. Do the work inside a savepoint.
                transfer_id = None
                try:
                    with conn.transaction():                           # SAVEPOINT
                        status, out, transfer_id = work(cur)
                except ApiError as e:                                  # ROLLBACK TO SAVEPOINT
                    status, out = e.status, e.body(request_id)

                # 3. Save the response on the key row.
                cur.execute(
                    """UPDATE idempotency_keys
                          SET status = 'completed', response_code = %s, response_body = %s,
                              transfer_id = %s, completed_at = now()
                        WHERE id = %s
                    RETURNING response_body""",
                    (status, Jsonb(out), transfer_id, claimed["id"]),
                )
                # Return the stored copy, so the first response and every replay are byte-identical.
                out = cur.fetchone()["response_body"]
            return status, out                                         # COMMIT happened above
        except _Replay as r:
            return _replay(r.row, h, request_id)
        except psycopg.errors.LockNotAvailable:
            return 409, ApiError(409, "IDEMPOTENCY_KEY_IN_PROGRESS",
                                 "a request with this key is still running; retry shortly").body(request_id)


class _Replay(Exception):
    def __init__(self, row):
        self.row = row


def _load(cur, scope_user_id, key):
    if scope_user_id is None:
        cur.execute("""SELECT request_hash, status, response_code, response_body
                         FROM idempotency_keys WHERE user_id IS NULL AND key = %s""", (key,))
    else:
        cur.execute("""SELECT request_hash, status, response_code, response_body
                         FROM idempotency_keys WHERE user_id = %s AND key = %s""", (scope_user_id, key))
    return cur.fetchone()


def _replay(row, h: str, request_id: str) -> tuple[int, dict]:
    if row is None:  # the other request rolled back between our INSERT and SELECT; let the client retry
        return 409, ApiError(409, "IDEMPOTENCY_KEY_IN_PROGRESS", "retry shortly").body(request_id)
    if row["request_hash"] != h:
        return 422, ApiError(422, "IDEMPOTENCY_KEY_REUSED",
                             "this Idempotency-Key was already used with a different request body").body(request_id)
    if row["status"] != "completed":
        return 409, ApiError(409, "IDEMPOTENCY_KEY_IN_PROGRESS",
                             "a request with this key is still running; retry shortly").body(request_id)
    return row["response_code"], row["response_body"]
