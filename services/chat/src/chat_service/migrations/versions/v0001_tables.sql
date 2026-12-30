-- Chat service tables. The event tables are created by the same migration. Message text is never logged, indexed or put in an event.

-- One per pair of profiles, whoever writes first.
CREATE TABLE conversations (
    id              uuid        PRIMARY KEY,
    profile_low     uuid        NOT NULL,
    profile_high    uuid        NOT NULL,
    -- requested: one message is held until the other side accepts or replies
    -- declined:  the requester is not told and still sees it as requested
    status          text        NOT NULL DEFAULT 'requested'
                                CHECK (status IN ('requested', 'accepted', 'declined')),
    requested_by    uuid        NOT NULL,  -- profile
    requested_at    timestamptz NOT NULL DEFAULT now(),
    -- The newest message's number. Unread = last_seq - last_read_seq.
    last_seq        bigint      NOT NULL DEFAULT 0,
    last_message_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (profile_low, profile_high),
    CONSTRAINT one_order_per_pair CHECK (profile_low < profile_high),
    CONSTRAINT requester_takes_part CHECK (requested_by IN (profile_low, profile_high))
);

CREATE INDEX inbox_low ON conversations (profile_low, last_message_at DESC, id DESC);
CREATE INDEX inbox_high ON conversations (profile_high, last_message_at DESC, id DESC);

-- seq counts 1, 2, 3... inside each conversation, with no gaps. A browser that
-- reconnects asks for everything after the last number it has.
CREATE TABLE messages (
    conversation_id   uuid        NOT NULL,
    seq               bigint      NOT NULL CHECK (seq > 0),
    sender_profile_id uuid        NOT NULL,
    -- Which admin wrote it. Shown only to their own side.
    sender_user_id    uuid        NOT NULL,
    -- Chosen by the browser, so a retry does not send twice.
    client_message_id uuid        NOT NULL,
    body              text        NOT NULL CHECK (char_length(body) <= 4000),
    created_at        timestamptz NOT NULL DEFAULT clock_timestamp(),
    deleted_at        timestamptz,
    PRIMARY KEY (conversation_id, seq),
    UNIQUE (conversation_id, sender_user_id, client_message_id),
    CONSTRAINT deleted_messages_are_blank CHECK ((deleted_at IS NOT NULL) = (body = ''))
) PARTITION BY HASH (conversation_id);

DO $$
BEGIN
    FOR i IN 0..31 LOOP
        EXECUTE format(
            'CREATE TABLE messages_p%s PARTITION OF messages
             FOR VALUES WITH (MODULUS 32, REMAINDER %s)', lpad(i::text, 2, '0'), i);
    END LOOP;
END $$;

-- Each person's place, so one admin reading does not mark it read for others.
CREATE TABLE read_states (
    conversation_id uuid   NOT NULL REFERENCES conversations (id),
    user_id         uuid   NOT NULL,
    last_read_seq   bigint NOT NULL,
    PRIMARY KEY (conversation_id, user_id)
);

-- One row per person who has sent something lately, so that nobody floods others. It is
-- counted in the message's own transaction, so a refused message costs nothing.
CREATE TABLE sending (
    user_id   uuid        PRIMARY KEY,
    minute_at timestamptz NOT NULL,  -- when the current minute began
    messages  int         NOT NULL,
    day_at    timestamptz NOT NULL,
    requests  int         NOT NULL
);
-- Deleted after a day.
CREATE INDEX sending_by_age ON sending (minute_at);

-- From profile.events. A message on its way while a profile is deleted is refused, so
-- nothing is left behind.
CREATE TABLE deleted_profiles (
    profile_id uuid PRIMARY KEY
);

-- Sending, after Profile has confirmed permission and no block:
--
--   INSERT INTO conversations (...) VALUES (...) ON CONFLICT DO NOTHING;
--   SELECT * FROM conversations WHERE profile_low = :low AND profile_high = :high FOR UPDATE;
--
--   1. This client_message_id exists already: return that message.
--   2. accepted: continue.
--   3. The sender is not the requester: they are replying, so set accepted.
--   4. requested by the sender: allowed if nothing was sent yet, or if
--      requested_at is over 30 days old (then set it to now). Otherwise 409.
--   5. declined, and the sender is the requester: the same 409.
--
--   6. Count it in sending. Over the limit: 429.
--
--   INSERT INTO messages with seq = last_seq + 1, update the conversation,
--   add MessageSent to outbox_events, commit, and only then acknowledge.
--
-- The row lock gives every message its number and settles two people writing to
-- each other for the first time at the same moment.
--
-- When a profile is deleted, blank the text of everything it sent.
