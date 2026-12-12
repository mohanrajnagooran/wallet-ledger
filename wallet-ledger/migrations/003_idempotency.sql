-- 003: idempotency keys. (user_id, key) is unique; that constraint is what
-- makes concurrent retries safe. NULLS NOT DISTINCT (Postgres 15+) means
-- requests with no user scope (POST /users, admin actions) still collide.
CREATE TABLE idempotency_keys (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id       bigint      REFERENCES users (id),
    key           uuid        NOT NULL,
    endpoint      text        NOT NULL,
    -- SHA-256 (hex) of endpoint + canonical JSON body.
    request_hash  text        NOT NULL CHECK (length(request_hash) = 64),
    status        text        NOT NULL DEFAULT 'in_progress' CHECK (status IN ('in_progress', 'completed')),
    response_code integer,
    response_body jsonb,
    transfer_id   bigint      REFERENCES transfers (id),
    created_at    timestamptz NOT NULL DEFAULT now(),
    completed_at  timestamptz,
    CONSTRAINT idempotency_keys_user_key_uq UNIQUE NULLS NOT DISTINCT (user_id, key),
    CONSTRAINT idempotency_keys_completed_has_response
        CHECK (status <> 'completed' OR (response_code IS NOT NULL AND response_body IS NOT NULL))
);
-- For the nightly clean-up of keys older than 24 hours.
CREATE INDEX idempotency_keys_created_at_idx ON idempotency_keys (created_at);
