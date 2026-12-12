-- 001: users, accounts, transfers, ledger entries, and the audit log.
-- Every table gets a system-generated BIGINT primary key.
-- Money is always BIGINT paise. Never FLOAT, never NUMERIC-with-rounding.

-- ---------------------------------------------------------------------------
-- users: data we do not control (name, email, phone) is never a key.
-- ---------------------------------------------------------------------------
CREATE TABLE users (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name        text        NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 200),
    email       text        NOT NULL CHECK (email ~ '^[^@[:space:]]+@[^@[:space:]]+$'),
    phone       text        NOT NULL CHECK (phone ~ '^\+?[0-9]{7,15}$'),
    kyc_status  text        NOT NULL DEFAULT 'pending'
                            CHECK (kyc_status IN ('pending', 'verified', 'rejected')),
    created_at  timestamptz NOT NULL DEFAULT now()
);
-- Unique, but not a primary key: people change emails and phone numbers.
CREATE UNIQUE INDEX users_email_uq ON users (lower(email));
CREATE UNIQUE INDEX users_phone_uq ON users (phone);

-- ---------------------------------------------------------------------------
-- accounts: user wallets AND system accounts live in one table, so a ledger
-- entry always points at exactly one account through one foreign key.
-- ---------------------------------------------------------------------------
CREATE TABLE accounts (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id     bigint      REFERENCES users (id),
    kind        text        NOT NULL
                            CHECK (kind IN ('user_wallet', 'system_cash_in', 'system_cash_out', 'system_revenue')),
    name        text        NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 100),
    currency    char(3)     NOT NULL DEFAULT 'INR' CHECK (currency = 'INR'),
    -- Stored (cached) balance in paise. Source of truth is ledger_entries;
    -- the nightly job proves the two agree.
    balance     bigint      NOT NULL DEFAULT 0,
    created_at  timestamptz NOT NULL DEFAULT now(),
    -- A user wallet has an owner; a system account has none.
    CONSTRAINT accounts_owner_matches_kind CHECK ((kind = 'user_wallet') = (user_id IS NOT NULL)),
    -- A user wallet can never go below zero. System accounts may.
    CONSTRAINT accounts_user_wallet_non_negative CHECK (kind <> 'user_wallet' OR balance >= 0)
);
CREATE UNIQUE INDEX accounts_user_wallet_name_uq ON accounts (user_id, lower(name)) WHERE user_id IS NOT NULL;
CREATE UNIQUE INDEX accounts_one_per_system_kind ON accounts (kind) WHERE user_id IS NULL;

-- ---------------------------------------------------------------------------
-- transfers: the business event. Money only moves through a transfer.
-- Each transfer has exactly one debit leg (from_account) and one credit leg
-- (to_account). A fee is its own transfer, linked to its parent.
-- ---------------------------------------------------------------------------
CREATE TABLE transfers (
    id                   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    type                 text        NOT NULL CHECK (type IN ('topup', 'p2p', 'withdrawal', 'fee', 'reversal')),
    status               text        NOT NULL CHECK (status IN ('held', 'completed', 'rejected', 'reversed')),
    amount               bigint      NOT NULL CHECK (amount > 0),
    from_account_id      bigint      NOT NULL REFERENCES accounts (id),
    to_account_id        bigint      NOT NULL REFERENCES accounts (id),
    -- A reversal points at the original; UNIQUE means at most one reversal each.
    reverses_transfer_id bigint      UNIQUE REFERENCES transfers (id),
    parent_transfer_id   bigint      REFERENCES transfers (id),
    note                 text        CHECK (length(note) <= 280),
    created_at           timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT transfers_distinct_accounts CHECK (from_account_id <> to_account_id),
    CONSTRAINT transfers_reversal_has_original CHECK ((type = 'reversal') = (reverses_transfer_id IS NOT NULL)),
    CONSTRAINT transfers_fee_has_parent CHECK ((type = 'fee') = (parent_transfer_id IS NOT NULL)),
    -- Only peer transfers go through fraud rules, so only they can be held or rejected.
    CONSTRAINT transfers_hold_only_p2p CHECK (status IN ('completed', 'reversed') OR type = 'p2p')
);
-- Fraud rules (velocity, 30-day average) and "my outgoing transfers" queries.
CREATE INDEX transfers_from_time_idx ON transfers (from_account_id, created_at);
-- "Have I paid this person before?" (new-payee rule).
CREATE INDEX transfers_from_to_idx ON transfers (from_account_id, to_account_id);

-- ---------------------------------------------------------------------------
-- ledger_entries: append-only. Amounts are positive; direction is separate.
-- debit = money leaves the account, credit = money arrives.
-- balance(account) = SUM(credits) - SUM(debits)
-- ---------------------------------------------------------------------------
CREATE TABLE ledger_entries (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    transfer_id bigint      NOT NULL REFERENCES transfers (id),
    account_id  bigint      NOT NULL REFERENCES accounts (id),
    direction   text        NOT NULL CHECK (direction IN ('debit', 'credit')),
    amount      bigint      NOT NULL CHECK (amount > 0),
    created_at  timestamptz NOT NULL DEFAULT now()
);
-- A wallet's statement, newest first; also serves per-account balance sums.
CREATE INDEX ledger_entries_account_time_idx ON ledger_entries (account_id, created_at DESC, id DESC);
-- A transfer's legs (GET /transfers/{id}, balance trigger).
CREATE INDEX ledger_entries_transfer_idx ON ledger_entries (transfer_id);

-- ---------------------------------------------------------------------------
-- transfer_status_history: who changed a transfer's status, and when.
-- ---------------------------------------------------------------------------
CREATE TABLE transfer_status_history (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    transfer_id bigint      NOT NULL REFERENCES transfers (id),
    from_status text,
    to_status   text        NOT NULL,
    changed_by  text        NOT NULL,
    reason      text,
    changed_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX transfer_status_history_transfer_idx ON transfer_status_history (transfer_id, changed_at);

-- ===========================================================================
-- Triggers: the database refuses invalid money states.
-- ===========================================================================

-- Append-only tables: no UPDATE, no DELETE, no TRUNCATE.
CREATE FUNCTION forbid_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only: % is not allowed', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'insufficient_privilege';
END $$;

CREATE TRIGGER ledger_entries_append_only
    BEFORE UPDATE OR DELETE ON ledger_entries
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER ledger_entries_no_truncate
    BEFORE TRUNCATE ON ledger_entries
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_change();
CREATE TRIGGER transfer_status_history_append_only
    BEFORE UPDATE OR DELETE ON transfer_status_history
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER transfers_no_delete
    BEFORE DELETE ON transfers
    FOR EACH ROW EXECUTE FUNCTION forbid_change();

-- A transfer's legs must be written together, in ONE statement, and must
-- match the transfer exactly: one debit on from_account, one credit on
-- to_account, both for transfer.amount, and only for a transfer that moved
-- money (completed or reversed). Checked once per INSERT statement.
CREATE FUNCTION ledger_entries_check_balanced() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    bad record;
BEGIN
    SELECT t.id,
           t.status,
           t.amount,
           COALESCE(SUM(e.amount) FILTER (WHERE e.direction = 'debit'), 0)  AS debits,
           COALESCE(SUM(e.amount) FILTER (WHERE e.direction = 'credit'), 0) AS credits
      INTO bad
      FROM transfers t
      JOIN ledger_entries e ON e.transfer_id = t.id
     WHERE t.id IN (SELECT DISTINCT transfer_id FROM new_entries)
     GROUP BY t.id
    HAVING t.status NOT IN ('completed', 'reversed')
        OR COALESCE(SUM(e.amount) FILTER (WHERE e.direction = 'debit'), 0)
           <> COALESCE(SUM(e.amount) FILTER (WHERE e.direction = 'credit'), 0)
        OR COALESCE(SUM(e.amount) FILTER (WHERE e.direction = 'debit'), 0) <> t.amount
        OR bool_or((e.direction = 'debit'  AND e.account_id <> t.from_account_id)
                OR (e.direction = 'credit' AND e.account_id <> t.to_account_id))
     LIMIT 1;

    IF FOUND THEN
        RAISE EXCEPTION 'ledger entries for transfer % do not balance (status %, amount %, debits %, credits %)',
            bad.id, bad.status, bad.amount, bad.debits, bad.credits
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END $$;

CREATE TRIGGER ledger_entries_balanced
    AFTER INSERT ON ledger_entries
    REFERENCING NEW TABLE AS new_entries
    FOR EACH STATEMENT EXECUTE FUNCTION ledger_entries_check_balanced();

-- Only a transfer's status may change, and only along legal paths:
--   held -> completed | rejected,   completed -> reversed
CREATE FUNCTION transfers_guard_update() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.type, NEW.amount, NEW.from_account_id, NEW.to_account_id, NEW.reverses_transfer_id,
        NEW.parent_transfer_id, NEW.note, NEW.created_at, NEW.id)
       IS DISTINCT FROM
       (OLD.type, OLD.amount, OLD.from_account_id, OLD.to_account_id, OLD.reverses_transfer_id,
        OLD.parent_transfer_id, OLD.note, OLD.created_at, OLD.id) THEN
        RAISE EXCEPTION 'only the status of transfer % may change', OLD.id
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
           (OLD.status = 'held'      AND NEW.status IN ('completed', 'rejected'))
        OR (OLD.status = 'completed' AND NEW.status = 'reversed')) THEN
        RAISE EXCEPTION 'illegal status change % -> % on transfer %', OLD.status, NEW.status, OLD.id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER transfers_guard_update
    BEFORE UPDATE ON transfers
    FOR EACH ROW EXECUTE FUNCTION transfers_guard_update();

-- Every status (the first one included) goes into the audit log. The app
-- sets app.actor / app.reason with SET LOCAL inside each transaction, so a
-- status can never change without a matching history row.
CREATE FUNCTION transfers_log_status() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    actor  text := COALESCE(NULLIF(current_setting('app.actor', true), ''), session_user::text);
    reason text := NULLIF(current_setting('app.reason', true), '');
BEGIN
    IF TG_OP = 'INSERT' THEN
        INSERT INTO transfer_status_history (transfer_id, from_status, to_status, changed_by, reason)
        VALUES (NEW.id, NULL, NEW.status, actor, reason);
    ELSIF NEW.status IS DISTINCT FROM OLD.status THEN
        INSERT INTO transfer_status_history (transfer_id, from_status, to_status, changed_by, reason)
        VALUES (NEW.id, OLD.status, NEW.status, actor, reason);
    END IF;
    RETURN NULL;
END $$;

CREATE TRIGGER transfers_log_status
    AFTER INSERT OR UPDATE OF status ON transfers
    FOR EACH ROW EXECUTE FUNCTION transfers_log_status();
