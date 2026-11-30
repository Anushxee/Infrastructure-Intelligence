-- Stage 22: durable security state. Kept in PostgreSQL (never Redis) so limits and replay protection survive an API restart, are shared by every worker,
-- and are atomic under concurrency (primary-key conflicts decide the winner of a race).

-- Signed-request replay protection: a (actor, nonce) pair can be accepted exactly once while its timestamp is still inside the tolerance window.
CREATE TABLE request_nonces (
    actor       TEXT        NOT NULL,
    nonce       TEXT        NOT NULL,
    expires_at  TIMESTAMPTZ NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (actor, nonce),
    CONSTRAINT nonce_shape CHECK (nonce ~ '^[A-Za-z0-9_-]{16,64}$')
);
CREATE INDEX idx_request_nonces_expiry ON request_nonces(expires_at);

-- Fixed-window rate counters, keyed by AUTHENTICATED identity (the actor) or, for failed authentication only, by client address.
CREATE TABLE rate_counters (
    identity      TEXT   NOT NULL,
    bucket        TEXT   NOT NULL,
    window_start  BIGINT NOT NULL,                  -- unix seconds, a multiple of the window length
    count         INT    NOT NULL CHECK (count >= 0),
    PRIMARY KEY (identity, bucket, window_start)
);
CREATE INDEX idx_rate_counters_window ON rate_counters(window_start);
