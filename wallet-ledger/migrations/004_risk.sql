-- 004: fraud rules (thresholds live here, not in code) and the flags they raise.
CREATE TABLE risk_rules (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code        text        NOT NULL UNIQUE,
    description text        NOT NULL,
    action      text        NOT NULL CHECK (action IN ('hold', 'flag')),
    params      jsonb       NOT NULL,
    enabled     boolean     NOT NULL DEFAULT true,
    updated_at  timestamptz NOT NULL DEFAULT now()
);

INSERT INTO risk_rules (code, description, action, params) VALUES
    ('velocity',
     'More than max_count outgoing transfers from one wallet within window_seconds',
     'hold', '{"max_count": 5, "window_seconds": 600}'),
    ('amount_spike',
     'Amount is over multiplier x the wallet''s average outgoing transfer over lookback_days',
     'hold', '{"multiplier": 5, "lookback_days": 30, "min_history": 1}'),
    ('new_payee_large',
     'First transfer to this recipient, above min_amount paise',
     'flag', '{"min_amount": 1000000}');

CREATE TABLE risk_flags (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    transfer_id     bigint      NOT NULL REFERENCES transfers (id),
    rule_code       text        NOT NULL REFERENCES risk_rules (code),
    action          text        NOT NULL CHECK (action IN ('hold', 'flag')),
    details         jsonb       NOT NULL DEFAULT '{}',
    -- Filled in by the nightly LLM step (Milestone 5, Part B).
    llm_label       text        CHECK (llm_label IN ('likely_ok', 'review', 'likely_fraud')),
    llm_explanation text,
    explained_at    timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT risk_flags_one_per_rule UNIQUE (transfer_id, rule_code)
);
-- The nightly job only reads flags that are not explained yet.
CREATE INDEX risk_flags_unexplained_idx ON risk_flags (created_at) WHERE llm_label IS NULL;
