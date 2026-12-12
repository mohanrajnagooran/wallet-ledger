-- 005: job locks and reconciliation reports.
CREATE TABLE job_locks (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_name         text        NOT NULL UNIQUE,
    last_started_at  timestamptz,
    last_finished_at timestamptz
);
INSERT INTO job_locks (job_name) VALUES ('reconciliation'), ('explain_flags'), ('idempotency_cleanup');

-- One row per run.
CREATE TABLE reconciliation_runs (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    started_at   timestamptz NOT NULL,
    finished_at  timestamptz,
    status       text        NOT NULL CHECK (status IN ('ok', 'mismatch', 'failed')),
    triggered_by text        NOT NULL,
    counts       jsonb       NOT NULL DEFAULT '{}',
    error        text
);

-- One row per problem found. The job reports; it never fixes.
CREATE TABLE reconciliation_issues (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id      bigint NOT NULL REFERENCES reconciliation_runs (id),
    check_name  text   NOT NULL,
    entity_type text   NOT NULL CHECK (entity_type IN ('ledger', 'transfer', 'account', 'ledger_entry')),
    entity_id   bigint,
    expected    bigint,
    actual      bigint,
    details     jsonb  NOT NULL DEFAULT '{}'
);
CREATE INDEX reconciliation_issues_run_idx ON reconciliation_issues (run_id);
