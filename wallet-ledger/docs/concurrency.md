# Break it first, then fix it (Milestone 2, Steps 2 and 3)

`python scripts/break_it.py` runs in its own scratch database. It fires 100
parallel transfers of ₹10 out of a wallet holding ₹500, three ways. Results
from one run (the numbers move a little between runs; the conclusions do not):

| variant | succeeded | rejected in code | rejected by CHECK | stored balance | balance from entries | paise moved out |
|---|---|---|---|---|---|---|
| naive, absolute write (`SET balance = <read> - amt`) | 100 | 0 | 0 | 48000 | -50000 | 100000 |
| naive, relative write (`SET balance = balance - amt`) | 50 | 0 | 50 | 0 | 0 | 50000 |
| real path: `SELECT ... FOR UPDATE` in id order | 50 | 50 | 0 | 0 | 0 | 50000 |

## What went wrong

**Naive, absolute write.** Every request did: read the balance, check it in
Python, sleep 5 ms (normal latency), write `balance = <what I read> - 1000`.
Most requests read ₹500 before anyone wrote, so all 100 passed the check.

- **Overdraft:** 100 transfers, ₹1,000 moved out of a ₹500 wallet.
- **Lost updates:** each write overwrote the one before it, so the stored
  balance says ₹480 left while the ledger says −₹500. The two sources of truth
  disagree, and the nightly job would flag this wallet.

**Naive, relative write.** `balance = balance - 1000` is applied to the latest
row version, so there are no lost updates. But the check in code never stopped
anything (0 rejections in code): the only thing that saved the wallet was the
database constraint `CHECK (kind <> 'user_wallet' OR balance >= 0)`, which
rejected 50 transfers at commit. That is why Milestone 1 asked for the
constraint: it is the last line of defence when application code is wrong.

## The fix (Step 3), as written in `app/ledger.py`

Inside one Read Committed transaction:

1. `SELECT id, kind, user_id, balance FROM accounts WHERE id = $1 FOR UPDATE`,
   once per account, **in ascending account id order**. A transfer from A to B
   and one from B to A both lock the lower id first, so neither can hold one
   lock while waiting for the other: no deadlock.
2. Re-read the balance from the locked row and reject (`422 INSUFFICIENT_FUNDS`)
   if it is too low. Nobody else can change it until we commit.
3. Insert the transfer, insert both ledger legs **in one INSERT** (a statement
   trigger rejects legs that do not balance), update the stored balances.
4. Commit. Any exception before this rolls everything back.

Result: exactly 50 succeed, 50 are rejected in code, the stored balance and the
ledger both say ₹0. `tests/test_stampede.py` runs this through the HTTP API 20
times in a row on every CI build.
