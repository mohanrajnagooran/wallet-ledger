"""API behaviour: transfers, reversals, fees, statements, errors."""
import random
import uuid

from conftest import balance, computed_balance, funded_wallet, new_user, new_wallet, post


def test_error_shape_everywhere(api):
    for r in (api.get("/wallets/999999999/balance"),
              api.get("/nope"),
              post(api, "/transfers", {"from_wallet_id": 1, "to_wallet_id": 2, "amount": "10"})):
        body = r.json()
        assert set(body) == {"code", "message", "request_id"}, body
        assert r.headers["X-Request-Id"]


def test_amounts_must_be_positive_integers(api):
    _, w = funded_wallet(api, 1_000)
    for bad in (0, -5, 1.5, "100", None):
        r = post(api, "/transfers/withdraw", {"wallet_id": w, "amount": bad})
        assert r.status_code == 400, bad
    assert balance(api, w) == 1_000


def test_topup_transfer_withdraw(api, sql):
    _, a = funded_wallet(api, 10_000, "Asha")
    b = new_wallet(api, new_user(api, "Rahul"))
    r = post(api, "/transfers", {"from_wallet_id": a, "to_wallet_id": b, "amount": 4_000, "note": "lunch"})
    assert r.status_code == 201
    r = post(api, "/transfers/withdraw", {"wallet_id": b, "amount": 1_500})
    assert r.status_code == 201
    assert balance(api, a) == 6_000 and balance(api, b) == 2_500
    assert computed_balance(sql, a) == 6_000 and computed_balance(sql, b) == 2_500

    t = api.get(f"/transfers/{r.json()['transfer_id']}").json()
    assert [(e["direction"], e["amount"]) for e in t["entries"]] == [("debit", 1_500), ("credit", 1_500)]


def test_withdrawal_fee_is_its_own_transfer(api, sql, monkeypatch):
    monkeypatch.setenv("WITHDRAWAL_FEE_PAISE", "500")
    _, w = funded_wallet(api, 10_000)
    r = post(api, "/transfers/withdraw", {"wallet_id": w, "amount": 2_000})
    assert r.status_code == 201
    fee = r.json()["fee"]
    assert fee["amount"] == 500
    assert balance(api, w) == 7_500
    t = api.get(f"/transfers/{fee['transfer_id']}").json()
    assert t["type"] == "fee" and t["parent_transfer_id"] == r.json()["transfer_id"]
    # the fee counts against the balance check
    r = post(api, "/transfers/withdraw", {"wallet_id": w, "amount": 7_100})
    assert r.status_code == 422 and r.json()["code"] == "INSUFFICIENT_FUNDS"


def test_cannot_send_to_self_or_unknown_wallet(api):
    _, w = funded_wallet(api, 1_000)
    r = post(api, "/transfers", {"from_wallet_id": w, "to_wallet_id": w, "amount": 10})
    assert r.status_code == 422 and r.json()["code"] == "SAME_WALLET"
    r = post(api, "/transfers", {"from_wallet_id": w, "to_wallet_id": 10**12, "amount": 10})
    assert r.status_code == 404 and r.json()["code"] == "WALLET_NOT_FOUND"
    r = post(api, "/transfers", {"from_wallet_id": 1, "to_wallet_id": w, "amount": 10})   # system account
    assert r.status_code == 404


def test_reversal_points_to_original_and_restores_balances(api, sql):
    _, a = funded_wallet(api, 10_000)
    b = new_wallet(api, new_user(api))
    tid = post(api, "/transfers", {"from_wallet_id": a, "to_wallet_id": b, "amount": 3_000}).json()["transfer_id"]

    r = post(api, f"/transfers/{tid}/reverse", {"reason": "sent to wrong person"})

    assert r.status_code == 201
    rev = r.json()
    assert rev["type"] == "reversal" and rev["reverses_transfer_id"] == tid
    assert (rev["from_account_id"], rev["to_account_id"]) == (b, a)
    assert balance(api, a) == 10_000 and balance(api, b) == 0
    original = api.get(f"/transfers/{tid}").json()
    assert original["status"] == "reversed" and original["reversed_by_transfer_id"] == rev["transfer_id"]
    # original entries are untouched; the reversal added two new ones
    assert len(original["entries"]) == 2

    again = post(api, f"/transfers/{tid}/reverse", {})
    assert again.status_code == 409 and again.json()["code"] == "ALREADY_REVERSED"
    nested = post(api, f"/transfers/{rev['transfer_id']}/reverse", {})
    assert nested.status_code == 409


def test_reversal_needs_funds_in_the_recipient_wallet(api):
    _, a = funded_wallet(api, 10_000)
    b = new_wallet(api, new_user(api))
    tid = post(api, "/transfers", {"from_wallet_id": a, "to_wallet_id": b, "amount": 3_000}).json()["transfer_id"]
    post(api, "/transfers/withdraw", {"wallet_id": b, "amount": 2_500})
    r = post(api, f"/transfers/{tid}/reverse", {})
    assert r.status_code == 422 and r.json()["code"] == "INSUFFICIENT_FUNDS"


def test_statement_newest_first_with_offset_and_cursor(api):
    _, a = funded_wallet(api, 100_000)
    b = new_wallet(api, new_user(api))
    for i in range(1, 8):
        post(api, "/transfers/withdraw", {"wallet_id": a, "amount": i * 100})
    post(api, "/transfers", {"from_wallet_id": a, "to_wallet_id": b, "amount": 50})

    full = api.get(f"/wallets/{a}/statement?limit=200").json()["entries"]
    assert len(full) == 9                       # 1 top-up + 7 withdrawals + 1 transfer
    assert full[0]["amount"] == 50 and full[-1]["type"] == "topup"
    keys = [(e["created_at"], e["entry_id"]) for e in full]
    assert keys == sorted(keys, reverse=True)

    by_offset, by_cursor, offset, cursor = [], [], 0, None
    while True:
        page = api.get(f"/wallets/{a}/statement", params={"limit": 4, "offset": offset}).json()
        by_offset += page["entries"]
        if "next_offset" not in page:
            break
        offset = page["next_offset"]
    while True:
        params = {"limit": 4} | ({"cursor": cursor} if cursor else {})
        page = api.get(f"/wallets/{a}/statement", params=params).json()
        by_cursor += page["entries"]
        cursor = page.get("next_cursor")
        if not cursor:
            break
    assert [e["entry_id"] for e in by_offset] == [e["entry_id"] for e in full]
    assert [e["entry_id"] for e in by_cursor] == [e["entry_id"] for e in full]


def test_duplicate_user_and_wallet(api):
    tag = uuid.uuid4().hex[:8]
    body = {"name": "Dup", "email": f"{tag}@example.com", "phone": "+91" + str(random.randint(6 * 10**9, 10**10 - 1))}
    assert post(api, "/users", body).status_code == 201
    r = post(api, "/users", {**body, "email": body["email"].upper()})
    assert r.status_code == 409 and r.json()["code"] == "USER_EXISTS"
    uid = new_user(api)
    new_wallet(api, uid, "main")
    r = post(api, f"/users/{uid}/wallets", {"name": "MAIN"})
    assert r.status_code == 409


def test_status_changes_are_audited_with_actor(api):
    _, a = funded_wallet(api, 10_000)
    b = new_wallet(api, new_user(api))
    tid = post(api, "/transfers", {"from_wallet_id": a, "to_wallet_id": b, "amount": 100}).json()["transfer_id"]
    api.post(f"/transfers/{tid}/reverse", json={"reason": "duplicate"},
             headers={"Idempotency-Key": str(uuid.uuid4()), "X-Admin-Id": "ops-7"})
    hist = api.get(f"/transfers/{tid}").json()["status_history"]
    assert [(h["from_status"], h["to_status"]) for h in hist] == [(None, "completed"), ("completed", "reversed")]
    assert hist[1]["changed_by"] == "admin:ops-7" and hist[1]["reason"] == "duplicate"
