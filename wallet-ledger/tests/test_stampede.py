"""Milestone 2 acceptance test: the stampede.

Put ₹500 in one wallet and fire 100 concurrent ₹10 transfers out of it.
Passes only if exactly 50 succeed, the wallet ends at ₹0 and is never
negative, and total debits equal total credits. Run 20 times in a row.
"""
import asyncio

import httpx
import pytest

from conftest import computed_balance, funded_wallet, key, ledger_totals, new_user, new_wallet

RUNS = 20


async def _fire(base_url, src, dst, n=100, amount=1000):
    limits = httpx.Limits(max_connections=n, max_keepalive_connections=n)
    async with httpx.AsyncClient(base_url=base_url, timeout=60, limits=limits) as client:
        async def one():
            return await client.post("/transfers", json={"from_wallet_id": src, "to_wallet_id": dst,
                                                         "amount": amount},
                                     headers={"Idempotency-Key": key()})
        return await asyncio.gather(*(one() for _ in range(n)))


@pytest.mark.parametrize("run", range(1, RUNS + 1))
def test_stampede(run, server, api, sql, rules_disabled):
    _, src = funded_wallet(api, 50_000, "Stampede Source")       # ₹500
    dst = new_wallet(api, new_user(api, "Stampede Target"))

    responses = asyncio.run(_fire(server, src, dst))
    codes = [r.status_code for r in responses]

    assert codes.count(201) == 50, codes
    assert codes.count(422) == 50, codes
    assert all(r.json()["code"] == "INSUFFICIENT_FUNDS" for r in responses if r.status_code == 422)

    # ends at ₹0, both the stored and the computed balance
    assert api.get(f"/wallets/{src}/balance").json()["balance"] == 0
    assert computed_balance(sql, src) == 0
    assert computed_balance(sql, dst) == 50_000

    # never negative: replay the wallet's entries in order and track the running balance
    running, lowest = 0, 0
    for e in sql.execute("SELECT direction, amount FROM ledger_entries WHERE account_id = %s ORDER BY id", (src,)):
        running += e["amount"] if e["direction"] == "credit" else -e["amount"]
        lowest = min(lowest, running)
    assert lowest == 0

    # exactly 50 money-moving transfers out of the wallet
    n = sql.execute("SELECT count(*) AS n FROM transfers WHERE from_account_id = %s", (src,)).fetchone()["n"]
    assert n == 50

    debits, credits = ledger_totals(sql)
    assert debits == credits
