"""Milestone 5, Part A: fraud rules hold or flag transfers before money moves."""
from conftest import balance, funded_wallet, new_user, new_wallet, post


def send(api, src, dst, amount):
    return post(api, "/transfers", {"from_wallet_id": src, "to_wallet_id": dst, "amount": amount})


def test_velocity_holds_the_sixth_transfer_in_ten_minutes(api, sql):
    _, src = funded_wallet(api, 100_000)
    dst = new_wallet(api, new_user(api))
    for _ in range(5):
        assert send(api, src, dst, 1_000).status_code == 201

    held = send(api, src, dst, 1_000)

    assert held.status_code == 202
    body = held.json()
    assert body["status"] == "held"
    assert {"rule": "velocity", "action": "hold"} in body["flags"]
    # a held transfer moves no money and writes no ledger entries
    assert balance(api, src) == 95_000
    n = sql.execute("SELECT count(*) AS n FROM ledger_entries WHERE transfer_id = %s",
                    (body["transfer_id"],)).fetchone()["n"]
    assert n == 0


def test_admin_release_moves_money_and_is_audited(api, sql):
    _, src = funded_wallet(api, 100_000)
    dst = new_wallet(api, new_user(api))
    for _ in range(5):
        send(api, src, dst, 1_000)
    tid = send(api, src, dst, 1_000).json()["transfer_id"]

    r = api.post(f"/admin/transfers/{tid}/release", json={"reason": "customer confirmed by phone"},
                 headers={"Idempotency-Key": "8f9d1f5e-0000-4000-8000-%012d" % tid, "X-Admin-Id": "neha"})

    assert r.status_code == 200 and r.json()["status"] == "completed"
    assert balance(api, src) == 94_000
    detail = api.get(f"/transfers/{tid}").json()
    assert [(h["from_status"], h["to_status"]) for h in detail["status_history"]] == [
        (None, "held"), ("held", "completed")]
    assert detail["status_history"][1]["changed_by"] == "admin:neha"
    assert detail["status_history"][1]["reason"] == "customer confirmed by phone"
    # releasing twice is a conflict
    again = post(api, f"/admin/transfers/{tid}/release", {})
    assert again.status_code == 409 and again.json()["code"] == "NOT_HELD"


def test_admin_reject_never_moves_money(api):
    _, src = funded_wallet(api, 100_000)
    dst = new_wallet(api, new_user(api))
    for _ in range(5):
        send(api, src, dst, 1_000)
    tid = send(api, src, dst, 1_000).json()["transfer_id"]
    r = post(api, f"/admin/transfers/{tid}/reject", {"reason": "suspicious"})
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    assert balance(api, src) == 95_000 and balance(api, dst) == 5_000


def test_amount_spike_holds(api):
    _, src = funded_wallet(api, 1_000_000)
    dst = new_wallet(api, new_user(api))
    assert send(api, src, dst, 1_000).status_code == 201
    assert send(api, src, dst, 3_000).status_code == 201          # average now ₹20
    r = send(api, src, dst, 10_001)                                # > 5 x ₹20
    assert r.status_code == 202
    assert {"rule": "amount_spike", "action": "hold"} in r.json()["flags"]


def test_new_payee_large_amount_is_flagged_but_allowed(api, sql):
    _, src = funded_wallet(api, 5_000_000)
    dst = new_wallet(api, new_user(api))
    r = send(api, src, dst, 1_500_000)                             # ₹15,000 to a new payee
    assert r.status_code == 201
    assert r.json()["flags"] == [{"rule": "new_payee_large", "action": "flag"}]
    assert balance(api, dst) == 1_500_000
    flag = sql.execute("SELECT rule_code, action FROM risk_flags WHERE transfer_id = %s",
                       (r.json()["transfer_id"],)).fetchone()
    assert flag == {"rule_code": "new_payee_large", "action": "flag"}


def test_thresholds_come_from_the_table(api, sql):
    sql.execute("""UPDATE risk_rules SET params = jsonb_set(params, '{max_count}', '2') WHERE code = 'velocity'""")
    try:
        _, src = funded_wallet(api, 100_000)
        dst = new_wallet(api, new_user(api))
        assert send(api, src, dst, 100).status_code == 201
        assert send(api, src, dst, 100).status_code == 201
        assert send(api, src, dst, 100).status_code == 202
    finally:
        sql.execute("""UPDATE risk_rules SET params = jsonb_set(params, '{max_count}', '5') WHERE code = 'velocity'""")


def test_held_transfer_with_insufficient_funds_at_release_is_refused(api):
    _, src = funded_wallet(api, 6_000)
    dst = new_wallet(api, new_user(api))
    for _ in range(5):
        send(api, src, dst, 1_000)
    tid = send(api, src, dst, 1_000).json()["transfer_id"]   # held, ₹10 left
    post(api, "/transfers/withdraw", {"wallet_id": src, "amount": 1_000})  # spends it
    r = post(api, f"/admin/transfers/{tid}/release", {})
    assert r.status_code == 422 and r.json()["code"] == "INSUFFICIENT_FUNDS"
    assert api.get(f"/transfers/{tid}").json()["status"] == "held"
