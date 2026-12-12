"""Milestone 2, Step 1: the two-session isolation lab, scripted.

Drives two real Postgres sessions (A and B) step by step and prints a
psql-style transcript: every command, which session ran it, and its output.
docs/isolation.md was produced by this script.

    python scripts/isolation_lab.py > lab_output.md
"""
import os
import sys

import psycopg

DSN = os.environ.get("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/wallet")


def fmt(cur):
    if cur.description is None:
        return cur.statusmessage
    cols = [d.name for d in cur.description]
    rows = cur.fetchall()
    widths = [max(len(c), *(len(str(r[i])) for r in rows)) if rows else len(c) for i, c in enumerate(cols)]
    line = " | ".join(c.ljust(w) for c, w in zip(cols, widths))
    sep = "-+-".join("-" * w for w in widths)
    body = [" | ".join(str(v).ljust(w) for v, w in zip(r, widths)) for r in rows]
    return "\n".join([" " + line, "-" + sep + "-", *(" " + b for b in body), f"({len(rows)} row{'s' if len(rows) != 1 else ''})"])


class Session:
    def __init__(self, name):
        self.name = name
        self.conn = psycopg.connect(DSN, autocommit=True)

    def run(self, sql, show=True):
        try:
            with self.conn.cursor() as cur:
                cur.execute(sql)
                out = fmt(cur)
        except psycopg.Error as e:
            out = f"ERROR:  {e.diag.message_primary}"
            if e.diag.message_detail:
                out += f"\nDETAIL:  {e.diag.message_detail}"
            if e.diag.message_hint:
                out += f"\nHINT:  {e.diag.message_hint}"
            out += f"\n(SQLSTATE {e.sqlstate})"
        if show:
            pad = "" if self.name == "A" else "                                        "
            BLOCK.append("\n".join(pad + line for line in f"{self.name}=# {sql};\n{out}".splitlines()))
        return out


BLOCK: list[str] = []


def flush():
    """Print the commands run since the last flush as one transcript block."""
    if BLOCK:
        print("```\n" + "\n".join(BLOCK) + "\n```\n")
        BLOCK.clear()


def setup(a):
    for s in [
        "DROP TABLE IF EXISTS lab_wallets, lab_owners",
        "CREATE TABLE lab_owners (id bigint PRIMARY KEY, name text NOT NULL)",
        "CREATE TABLE lab_wallets (id bigint PRIMARY KEY, owner_id bigint REFERENCES lab_owners, balance bigint NOT NULL)",
        "INSERT INTO lab_owners VALUES (1, 'Asha')",
        "INSERT INTO lab_wallets VALUES (1, 1, 50000), (2, 1, 30000)",
    ]:
        a.run(s, show=False)


def case_read_committed(a, b):
    flush()
    print("## Case 1: Read Committed (the default)\n")
    flush()
    print("Session A reads wallet 1, session B changes it and commits, session A reads again.\n")
    setup(a)
    a.run("BEGIN ISOLATION LEVEL READ COMMITTED")
    a.run("SELECT id, balance FROM lab_wallets WHERE id = 1")
    b.run("BEGIN")
    b.run("UPDATE lab_wallets SET balance = balance - 10000 WHERE id = 1")
    b.run("COMMIT")
    a.run("SELECT id, balance FROM lab_wallets WHERE id = 1")
    a.run("COMMIT")


def case_repeatable_read(a, b):
    flush()
    print("## Case 2: Repeatable Read\n")
    flush()
    print("Same steps, but session A uses REPEATABLE READ.\n")
    setup(a)
    a.run("BEGIN ISOLATION LEVEL REPEATABLE READ")
    a.run("SELECT id, balance FROM lab_wallets WHERE id = 1")
    b.run("BEGIN")
    b.run("UPDATE lab_wallets SET balance = balance - 10000 WHERE id = 1")
    b.run("COMMIT")
    a.run("SELECT id, balance FROM lab_wallets WHERE id = 1")
    flush()
    print("Session A now tries to write based on what it read:\n")
    a.run("UPDATE lab_wallets SET balance = balance - 5000 WHERE id = 1")
    a.run("ROLLBACK")
    a.run("SELECT id, balance FROM lab_wallets WHERE id = 1")


def case_serializable(a, b):
    flush()
    print("## Case 3: Serializable\n")
    flush()
    print("Rule: Asha's two wallets together must hold at least ₹0. Each session reads the total, "
          "sees ₹800, and withdraws ₹600 from a *different* wallet. No row is written by both, "
          "so row locks never collide. That is write skew.\n")
    flush()
    print("### 3a. Under Repeatable Read the anomaly gets through\n")
    setup(a)
    a.run("BEGIN ISOLATION LEVEL REPEATABLE READ")
    b.run("BEGIN ISOLATION LEVEL REPEATABLE READ")
    a.run("SELECT sum(balance) AS total FROM lab_wallets WHERE owner_id = 1")
    b.run("SELECT sum(balance) AS total FROM lab_wallets WHERE owner_id = 1")
    a.run("UPDATE lab_wallets SET balance = balance - 60000 WHERE id = 1")
    b.run("UPDATE lab_wallets SET balance = balance - 60000 WHERE id = 2")
    a.run("COMMIT")
    b.run("COMMIT")
    a.run("SELECT sum(balance) AS total FROM lab_wallets WHERE owner_id = 1")
    flush()
    print("### 3b. Under Serializable one of them is aborted\n")
    setup(a)
    a.run("BEGIN ISOLATION LEVEL SERIALIZABLE")
    b.run("BEGIN ISOLATION LEVEL SERIALIZABLE")
    a.run("SELECT sum(balance) AS total FROM lab_wallets WHERE owner_id = 1")
    b.run("SELECT sum(balance) AS total FROM lab_wallets WHERE owner_id = 1")
    a.run("UPDATE lab_wallets SET balance = balance - 60000 WHERE id = 1")
    b.run("UPDATE lab_wallets SET balance = balance - 60000 WHERE id = 2")
    a.run("COMMIT")
    b.run("COMMIT")
    a.run("SELECT sum(balance) AS total FROM lab_wallets WHERE owner_id = 1")
    flush()
    print("### 3c. Serializable, both write the same row\n")
    setup(a)
    a.run("BEGIN ISOLATION LEVEL SERIALIZABLE")
    b.run("BEGIN ISOLATION LEVEL SERIALIZABLE")
    a.run("SELECT balance FROM lab_wallets WHERE id = 1")
    b.run("SELECT balance FROM lab_wallets WHERE id = 1")
    a.run("UPDATE lab_wallets SET balance = 50000 - 40000 WHERE id = 1")
    a.run("COMMIT")
    b.run("UPDATE lab_wallets SET balance = 50000 - 40000 WHERE id = 1")
    b.run("ROLLBACK")


def case_repeatable_read_join(a, b):
    flush()
    print("## Case 4: Repeatable Read with a join\n")
    flush()
    print("Session A joins two tables. Session B changes BOTH tables (renames the owner, moves money, "
          "adds a wallet) and commits.\n")
    setup(a)
    a.run("BEGIN ISOLATION LEVEL REPEATABLE READ")
    a.run("SELECT o.name, w.id, w.balance FROM lab_owners o JOIN lab_wallets w ON w.owner_id = o.id ORDER BY w.id")
    b.run("BEGIN")
    b.run("UPDATE lab_owners SET name = 'Asha K' WHERE id = 1")
    b.run("UPDATE lab_wallets SET balance = balance + 99 WHERE id = 2")
    b.run("INSERT INTO lab_wallets VALUES (3, 1, 12345)")
    b.run("COMMIT")
    a.run("SELECT o.name, w.id, w.balance FROM lab_owners o JOIN lab_wallets w ON w.owner_id = o.id ORDER BY w.id")
    a.run("COMMIT")
    a.run("SELECT o.name, w.id, w.balance FROM lab_owners o JOIN lab_wallets w ON w.owner_id = o.id ORDER BY w.id")


def main():
    a, b = Session("A"), Session("B")
    version = a.conn.execute("SHOW server_version").fetchone()[0]
    print(f"Transcript generated by `scripts/isolation_lab.py` against PostgreSQL {version}. "
          "Session B's commands are indented to the right.\n")
    for case in (case_read_committed, case_repeatable_read, case_serializable, case_repeatable_read_join):
        case(a, b)
        flush()
    a.run("DROP TABLE lab_wallets, lab_owners", show=False)


if __name__ == "__main__":
    sys.exit(main())
