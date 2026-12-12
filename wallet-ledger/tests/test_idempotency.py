"""Milestone 3 acceptance tests: never charge twice."""
import asyncio

import httpx

from conftest import balance, funded_wallet, key, new_user, new_wallet, post


def count_transfers(sql, src):
    return sql.execute("SELECT count(*) AS n FROM transfers WHERE from_account_id = %s", (src,)).fetchone()["n"]


def test_same_request_five_times_creates_one_transfer(api, sql):
    _, src = funded_wallet(api, 100_000)
    dst = new_wallet(api, new_user(api))
    k = key()
    body = {"from_wallet_id": src, "to_wallet_id": dst, "amount": 2_500, "note": "rent share"}

    responses = [post(api, "/transfers", body, idem=k) for _ in range(5)]

    assert {r.status_code for r in responses} == {201}
    assert len({r.content for r in responses}) == 1          # byte-identical bodies
    assert count_transfers(sql, src) == 1
    assert balance(api, src) == 97_500


def test_same_key_ten_times_in_parallel_creates_one_transfer(server, api, sql):
    _, src = funded_wallet(api, 100_000)
    dst = new_wallet(api, new_user(api))
    k = key()
    body = {"from_wallet_id": src, "to_wallet_id": dst, "amount": 1_000}

    async def fire():
        async with httpx.AsyncClient(base_url=server, timeout=30) as client:
            return await asyncio.gather(*(client.post("/transfers", json=body, headers={"Idempotency-Key": k})
                                          for _ in range(10)))

    responses = asyncio.run(fire())

    assert count_transfers(sql, src) == 1
    assert balance(api, src) == 99_000
    ok = [r for r in responses if r.status_code == 201]
    assert ok, [r.status_code for r in responses]
    assert len({r.json()["transfer_id"] for r in ok}) == 1
    # anything that was not a replay was told to retry, never charged again
    assert all(r.status_code in (201, 409) for r in responses)


def test_same_key_different_amount_is_rejected_and_moves_no_money(api, sql):
    _, src = funded_wallet(api, 100_000)
    dst = new_wallet(api, new_user(api))
    k = key()
    first = post(api, "/transfers", {"from_wallet_id": src, "to_wallet_id": dst, "amount": 1_000}, idem=k)
    assert first.status_code == 201

    second = post(api, "/transfers", {"from_wallet_id": src, "to_wallet_id": dst, "amount": 9_000}, idem=k)

    assert second.status_code == 422
    assert second.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert count_transfers(sql, src) == 1
    assert balance(api, src) == 99_000
    assert balance(api, dst) == 1_000


def test_missing_or_bad_key_is_400(api):
    _, src = funded_wallet(api, 1_000)
    r = api.post("/transfers/withdraw", json={"wallet_id": src, "amount": 100})
    assert r.status_code == 400 and r.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    r = api.post("/transfers/withdraw", json={"wallet_id": src, "amount": 100},
                 headers={"Idempotency-Key": "not-a-uuid"})
    assert r.status_code == 400 and r.json()["code"] == "IDEMPOTENCY_KEY_INVALID"
    assert balance(api, src) == 1_000


def test_business_errors_are_saved_and_replayed(api):
    """An INSUFFICIENT_FUNDS answer is saved on the key: a retry with the same key
    gets the same answer even after a top-up. A new key is a new attempt."""
    _, src = funded_wallet(api, 500)
    k = key()
    first = post(api, "/transfers/withdraw", {"wallet_id": src, "amount": 1_000}, idem=k)
    assert first.status_code == 422 and first.json()["code"] == "INSUFFICIENT_FUNDS"

    post(api, "/transfers/topup", {"wallet_id": src, "amount": 5_000})
    again = post(api, "/transfers/withdraw", {"wallet_id": src, "amount": 1_000}, idem=k)
    assert again.status_code == 422 and again.content == first.content

    fresh = post(api, "/transfers/withdraw", {"wallet_id": src, "amount": 1_000})
    assert fresh.status_code == 201
    assert balance(api, src) == 4_500


def test_keys_are_scoped_per_user(api, sql):
    """Two different users may happen to pick the same key."""
    _, a = funded_wallet(api, 10_000)
    _, b = funded_wallet(api, 10_000)
    k = key()
    assert post(api, "/transfers/withdraw", {"wallet_id": a, "amount": 100}, idem=k).status_code == 201
    assert post(api, "/transfers/withdraw", {"wallet_id": b, "amount": 100}, idem=k).status_code == 201
    assert balance(api, a) == 9_900 and balance(api, b) == 9_900


def test_key_is_stored_with_hash_and_response(api, sql):
    _, src = funded_wallet(api, 10_000)
    k = key()
    r = post(api, "/transfers/withdraw", {"wallet_id": src, "amount": 100}, idem=k)
    row = sql.execute("SELECT status, response_code, length(request_hash) AS h, transfer_id "
                      "FROM idempotency_keys WHERE key = %s", (k,)).fetchone()
    assert row == {"status": "completed", "response_code": 201, "h": 64, "transfer_id": r.json()["transfer_id"]}
