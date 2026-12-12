# Schema design (Milestone 1)

The schema was designed from the requirements before any application code.
The migrations in `migrations/` build it from an empty database.

## 1. Nouns in the requirements

For each noun: do we need to store extra information about it? If yes, it is a table.

| noun | table? | why |
|---|---|---|
| user | **`users`** | We store name, email, phone, KYC status. |
| wallet | **`accounts`** (kind `user_wallet`) | Has an owner, a name, a currency and a balance. |
| system account (cash-in, cash-out, revenue) | **`accounts`** (kind `system_*`) | Same shape as a wallet minus the owner; must be on the other side of every top-up, withdrawal and fee. See "why one table" below. |
| account | **`accounts`** | The umbrella for wallets and system accounts: the thing a ledger line hits. |
| transfer | **`transfers`** | The business event: type, status, amount, time, from/to, note, links to an original (reversal) or parent (fee). |
| ledger entry (debit / credit) | **`ledger_entries`** | One line per account per transfer, append-only. |
| idempotency key | **`idempotency_keys`** | Key, request hash, status and the saved response. |
| audit log / status change | **`transfer_status_history`** | Who changed a transfer's status, from what to what, when and why. |
| fraud rule | **`risk_rules`** | Thresholds must live in the database, not in code. |
| flag | **`risk_flags`** | Which rule fired on which transfer, plus the LLM explanation and label. |
| nightly job / run | **`reconciliation_runs`** | Start, end, status, counts for every run. |
| mismatch / problem | **`reconciliation_issues`** | One row per problem: check, id, expected, actual. |
| job lock | **`job_locks`** | A row per job to `SELECT ... FOR UPDATE NOWAIT` on, so runs never overlap. |
| name, email, phone | no (columns) | Plain attributes of a user. |
| KYC status | no (column + CHECK) | Three fixed values; no extra data to store about each. |
| currency | no (column + CHECK) | INR only; a `currencies` table would hold one row. |
| balance | no (column) | A number on an account (cached; see the README). |
| type, direction | no (columns + CHECK) | Small fixed vocabularies. |
| reversal, fee | no (a transfer `type`) | A reversal *is* a transfer; it only needs a pointer to the original. |
| statement | no | A query over `ledger_entries`, never stored. |
| question / answer (Q&A) | no | Computed on request from the ledger. |
| admin | no | No admin data is needed; the actor's id is recorded as text in the audit log. |
| payee / counterparty | no | The other account of a transfer. |

## 2. Cardinality, both sides

| pair | one side | other side | result | foreign key |
|---|---|---|---|---|
| user – wallet | a user has many wallets | a wallet has at most one user (system accounts have none) | **1 : M** (optional on the account side) | `accounts.user_id` (nullable, CHECK ties it to `kind`) |
| transfer – ledger entry | a transfer has 2 entries (≥ 2 in general) | an entry belongs to exactly one transfer | **1 : M** | `ledger_entries.transfer_id` NOT NULL |
| account – ledger entry | an account has many entries | an entry hits exactly one account | **1 : M** | `ledger_entries.account_id` NOT NULL |
| account – transfer (source) | an account sends many transfers | a transfer has one source | **1 : M** | `transfers.from_account_id` |
| account – transfer (destination) | an account receives many transfers | a transfer has one destination | **1 : M** | `transfers.to_account_id` |
| transfer – reversal | a transfer is reversed at most once | a reversal undoes exactly one transfer | **1 : 1** (optional) | `transfers.reverses_transfer_id` UNIQUE |
| transfer – fee | a withdrawal has at most one fee (by our rule) | a fee belongs to one parent | **1 : M** in the schema | `transfers.parent_transfer_id` |
| transfer – status change | a transfer has many status changes | a change is for one transfer | **1 : M** | `transfer_status_history.transfer_id` |
| user – idempotency key | a user sends many keys | a key belongs to one user (or none for unscoped calls) | **1 : M** | `idempotency_keys.user_id`, UNIQUE NULLS NOT DISTINCT (user_id, key) |
| transfer – idempotency key | a transfer is created by one request | a key creates at most one transfer | **1 : 1** (optional) | `idempotency_keys.transfer_id` |
| transfer – risk rule | a transfer can trip many rules | a rule flags many transfers | **M : N** | mapping table **`risk_flags`** (transfer_id, rule_code), UNIQUE pair |
| reconciliation run – issue | a run finds many issues | an issue is from one run | **1 : M** | `reconciliation_issues.run_id` |

No M:N relationship hides elsewhere: wallets and transfers look M:N, but every
transfer has exactly one source and one destination, so it is two 1:M links.

## 3. ER diagram

```mermaid
erDiagram
    users ||--o{ accounts : "owns (wallets)"
    accounts ||--o{ transfers : "from_account_id"
    accounts ||--o{ transfers : "to_account_id"
    transfers ||--|{ ledger_entries : "has 2 legs"
    accounts ||--o{ ledger_entries : "hit by"
    transfers |o--o| transfers : "reverses_transfer_id (unique)"
    transfers |o--o{ transfers : "parent_transfer_id (fee)"
    transfers ||--o{ transfer_status_history : "audit log"
    users |o--o{ idempotency_keys : "scopes"
    transfers |o--o| idempotency_keys : "created by"
    transfers ||--o{ risk_flags : "flagged"
    risk_rules ||--o{ risk_flags : "fired"
    reconciliation_runs ||--o{ reconciliation_issues : "found"

    users {
        bigint id PK
        text name
        text email "unique (lower)"
        text phone "unique"
        text kyc_status "pending|verified|rejected"
        timestamptz created_at
    }
    accounts {
        bigint id PK
        bigint user_id FK "null for system accounts"
        text kind "user_wallet|system_cash_in|system_cash_out|system_revenue"
        text name
        char currency "INR"
        bigint balance "paise; >= 0 for user wallets"
        timestamptz created_at
    }
    transfers {
        bigint id PK
        text type "topup|p2p|withdrawal|fee|reversal"
        text status "held|completed|rejected|reversed"
        bigint amount "paise, > 0"
        bigint from_account_id FK
        bigint to_account_id FK
        bigint reverses_transfer_id FK "unique"
        bigint parent_transfer_id FK
        text note
        timestamptz created_at
    }
    ledger_entries {
        bigint id PK
        bigint transfer_id FK
        bigint account_id FK
        text direction "debit|credit"
        bigint amount "paise, > 0"
        timestamptz created_at
    }
    transfer_status_history {
        bigint id PK
        bigint transfer_id FK
        text from_status
        text to_status
        text changed_by
        text reason
        timestamptz changed_at
    }
    idempotency_keys {
        bigint id PK
        bigint user_id FK
        uuid key
        text endpoint
        text request_hash "sha256"
        text status "in_progress|completed"
        int response_code
        jsonb response_body
        bigint transfer_id FK
        timestamptz created_at
    }
    risk_rules {
        bigint id PK
        text code "unique"
        text action "hold|flag"
        jsonb params "thresholds"
        boolean enabled
    }
    risk_flags {
        bigint id PK
        bigint transfer_id FK
        text rule_code FK
        text action
        jsonb details
        text llm_label
        text llm_explanation
    }
    reconciliation_runs {
        bigint id PK
        timestamptz started_at
        timestamptz finished_at
        text status "ok|mismatch|failed"
        jsonb counts
    }
    reconciliation_issues {
        bigint id PK
        bigint run_id FK
        text check_name
        text entity_type
        bigint entity_id
        bigint expected
        bigint actual
    }
    job_locks {
        bigint id PK
        text job_name "unique"
    }
```

## 4. Invalid money states the database refuses

| rule | how |
|---|---|
| money is whole paise | every amount/balance column is `BIGINT` (a test checks the catalog) |
| entry amounts are positive, direction stored separately | `CHECK (amount > 0)`, `CHECK (direction IN ('debit','credit'))` |
| a user wallet never goes negative; system accounts may | `CHECK (kind <> 'user_wallet' OR balance >= 0)` |
| an account has an owner iff it is a wallet | `CHECK ((kind = 'user_wallet') = (user_id IS NOT NULL))` |
| one of each system account | partial unique index on `kind WHERE user_id IS NULL` |
| a transfer's legs balance and match it | statement-level `AFTER INSERT` trigger on `ledger_entries`: debits = credits = transfer.amount, debit on `from_account`, credit on `to_account`, and only for completed/reversed transfers |
| entries are never updated or deleted | `BEFORE UPDATE OR DELETE` and `BEFORE TRUNCATE` triggers raise |
| transfers are never deleted; only `status` changes, along legal paths | `BEFORE UPDATE` / `BEFORE DELETE` triggers |
| every status change is audited | `AFTER INSERT OR UPDATE OF status` trigger writes `transfer_status_history` (actor from `SET LOCAL app.actor`) |
| at most one reversal per transfer | `UNIQUE (reverses_transfer_id)` |
| a reversal points at its original; a fee at its parent | `CHECK ((type = 'reversal') = (reverses_transfer_id IS NOT NULL))`, same for fees |
| only peer transfers can be held/rejected | `CHECK (status IN ('completed','reversed') OR type = 'p2p')` |
| an idempotency key is unique per user | `UNIQUE NULLS NOT DISTINCT (user_id, key)` |

## 5. Indexes, each for a real query

| index | query it serves |
|---|---|
| `ledger_entries (account_id, created_at DESC, id DESC)` | a wallet's statement, newest first, offset or keyset; per-account sums |
| `ledger_entries (transfer_id)` | a transfer's legs (API, balance trigger, check 2) |
| `transfers (from_account_id, created_at)` | velocity and 30-day-average fraud rules |
| `transfers (from_account_id, to_account_id)` | "first transfer to this payee?" rule |
| `users (lower(email))`, `users (phone)` unique | duplicate sign-ups |
| `idempotency_keys (created_at)` | nightly clean-up of keys older than 24 h |
| `risk_flags (created_at) WHERE llm_label IS NULL` | nightly "explain today's flags" step |
| `transfer_status_history (transfer_id, changed_at)` | a transfer's audit log |

Every index slows down writes: a transfer writes 1 transfer row, 2 entry rows
and 1 history row, which touches 2 + 2×2 + 1 = 7 index entries plus primary
keys. We stopped there: for example there is no index on
`transfers (to_account_id)` because no query in the API needs it (incoming
money is found through the entries index).
