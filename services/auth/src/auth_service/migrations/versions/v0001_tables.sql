-- Auth service tables. Also uses outbox_events and processed_events from
-- _shared.sql.
-- Signing keys are never stored here; they live in the secret store.

CREATE TABLE users (
    id                    uuid        PRIMARY KEY,
    -- For contact only. Never used to identify anyone, and not unique: an
    -- address can move from one Google account to another.
    email                 text,
    status                text        NOT NULL DEFAULT 'active'
                                      CHECK (status IN ('active', 'banned', 'deleting', 'deleted')),
    is_synthetic          boolean     NOT NULL DEFAULT false,
    version               bigint      NOT NULL DEFAULT 1,
    created_at            timestamptz NOT NULL DEFAULT now(),
    deletion_requested_at timestamptz,

    -- A deleted user stays as an empty row, so IDs held by other services never
    -- point at someone else.
    CONSTRAINT only_deleted_users_have_no_email CHECK ((status = 'deleted') = (email IS NULL)),
    CONSTRAINT deletion_has_a_date CHECK (
        (status IN ('deleting', 'deleted')) = (deletion_requested_at IS NOT NULL)
    )
);

-- A ban arrives on moderation.events. It moves active to banned, revokes every
-- session and sends UserBanned. Lifting it moves banned back to active. Any other
-- status is left alone.

-- Finds accounts whose 30 days are over.
CREATE INDEX users_awaiting_erasure
    ON users (deletion_requested_at) WHERE status = 'deleting';

-- provider_user_id is Google's sub. Removed when the user is erased.
-- The primary key also settles two first sign-ins at once: the loser rolls back
-- its new user and reads the winner's.
CREATE TABLE identities (
    provider         text        NOT NULL CHECK (provider IN ('google')),
    provider_user_id text        NOT NULL,
    user_id          uuid        NOT NULL REFERENCES users (id),
    created_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (provider, provider_user_id)
);

CREATE INDEX identities_by_user ON identities (user_id);

-- One row per signed-in browser. Tokens are random, so SHA-256 without a salt
-- is enough; the raw values are never stored.
CREATE TABLE sessions (
    id                  uuid        PRIMARY KEY,
    user_id             uuid        NOT NULL REFERENCES users (id),
    refresh_token_hash  bytea       NOT NULL CHECK (octet_length(refresh_token_hash) = 32),
    -- The token replaced last, still tolerated for 30 seconds because two tabs
    -- can refresh at the same moment.
    previous_token_hash bytea       CHECK (octet_length(previous_token_hash) = 32),
    rotated_at          timestamptz,
    -- Fixed for the session and copied into each access token.
    csrf_token_hash     bytea       NOT NULL CHECK (octet_length(csrf_token_hash) = 32),
    created_at          timestamptz NOT NULL DEFAULT now(),
    -- Set at sign-in and never extended.
    expires_at          timestamptz NOT NULL DEFAULT now() + interval '30 days',
    revoked_at          timestamptz,
    CONSTRAINT rotation_is_complete CHECK ((previous_token_hash IS NULL) = (rotated_at IS NULL))
);

CREATE INDEX live_sessions_by_user ON sessions (user_id) WHERE revoked_at IS NULL;
CREATE INDEX sessions_by_expiry ON sessions (expires_at);

-- Refreshing. The refresh token is "<session id>.<secret>".
--
--   UPDATE sessions
--   SET previous_token_hash = refresh_token_hash, refresh_token_hash = :new,
--       rotated_at = clock_timestamp()
--   WHERE id = :id AND refresh_token_hash = :presented
--     AND revoked_at IS NULL AND expires_at > now();
--
-- 1 row:  send a new refresh token and access token.
-- 0 rows: read the session again, then
--   expired or revoked                          -> 401
--   matches previous_token_hash, under 30 s old -> send only a new access token;
--                                                  the other tab got the new one
--   anything else                               -> an old token was reused, so it
--                                                  may be stolen: revoke, then 401
