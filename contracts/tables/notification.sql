-- Notification service tables. Also uses outbox_events and processed_events
-- from _shared.sql.

-- Copies of other services' facts, kept up to date from events, so an alert or
-- email needs no calls. They only decide who to tell and what to call people,
-- never who may do something. A removed admin might get one last alert, but
-- opening it still goes through a real permission check.

-- From auth.events, plus the phone number, which is collected here.
CREATE TABLE recipients (
    user_id           uuid        PRIMARY KEY,
    email             text,       -- null if another event arrived first
    -- E.164, such as +919876543210. Set only after the code was entered.
    phone             text        CHECK (phone ~ '^\+[1-9][0-9]{6,14}$'),
    is_synthetic      boolean     NOT NULL DEFAULT false,  -- always the test sender
    is_active         boolean     NOT NULL DEFAULT true,   -- false when banned or deleting
    -- The newest notification's number. Taken by locking this row.
    last_seq          bigint      NOT NULL DEFAULT 0
);

-- From profile.events.
CREATE TABLE known_profiles (
    profile_id   uuid   PRIMARY KEY,
    type         text   NOT NULL,
    display_name text   NOT NULL,
    status       text   NOT NULL,
    version      bigint NOT NULL  -- ignore older events
);

-- From profile.events: owners, and bands' current admins.
CREATE TABLE profile_controllers (
    profile_id uuid NOT NULL,
    user_id    uuid NOT NULL,
    PRIMARY KEY (profile_id, user_id)
);
CREATE INDEX profiles_by_controller ON profile_controllers (user_id);

-- From social.events: who asked to hear about a concert.
CREATE TABLE concert_followers (
    concert_id uuid NOT NULL,
    profile_id uuid NOT NULL,
    PRIMARY KEY (concert_id, profile_id)
);

-- One row per person told. Everything the browser shows comes from here.
CREATE TABLE notifications (
    user_id          uuid        NOT NULL,
    -- Counts up for each person, in the order rows become visible, so a browser
    -- that reconnects with its last number misses nothing. A shared sequence
    -- would not do: 11 can be committed before 10.
    seq              bigint      NOT NULL,
    type             text        NOT NULL,  -- see notification.yaml
    -- Which of the user's profiles it is about.
    profile_id       uuid,
    actor_profile_id uuid,
    subject_type     text        NOT NULL,
    subject_id       uuid        NOT NULL,
    payload          jsonb       NOT NULL DEFAULT '{}',  -- never message text
    source_event_id  uuid        NOT NULL,
    -- For alerts that would pile up, such as "new messages from X". While one is
    -- unread, another with the same key is not added.
    collapse_key     text,
    created_at       timestamptz NOT NULL DEFAULT now(),
    read_at          timestamptz,
    PRIMARY KEY (user_id, seq),
    -- A repeated event tells nobody twice.
    UNIQUE (source_event_id, user_id, type)
);

CREATE UNIQUE INDEX one_unread_per_key
    ON notifications (user_id, collapse_key) WHERE read_at IS NULL AND collapse_key IS NOT NULL;
CREATE INDEX unread_notifications ON notifications (user_id, seq DESC) WHERE read_at IS NULL;

-- Adding notifications for a batch of up to 1000 people:
--   1. SELECT ... FROM recipients WHERE user_id = ANY(:ids) ORDER BY user_id FOR UPDATE;
--      The fixed order stops two workers from deadlocking.
--   2. Leave out anyone who already has this event, or an unread row with this
--      collapse_key.
--   3. Insert with seq = last_seq + 1, update last_seq, insert deliveries, and
--      add one job per delivery to outbox_events.
--   4. Commit, then publish each user's new seq on their Redis channel.

-- One row per outside message. The browser list needs none.
CREATE TABLE deliveries (
    id                  uuid        PRIMARY KEY,
    user_id             uuid        NOT NULL,
    seq                 bigint      NOT NULL,
    channel             text        NOT NULL CHECK (channel IN ('email', 'sms', 'whatsapp', 'push')),
    -- sending: handed to the provider, answer not known yet
    -- unknown: the worker stopped while sending
    status              text        NOT NULL DEFAULT 'pending'
                                    CHECK (status IN ('pending', 'sending', 'sent', 'failed',
                                                      'skipped', 'unknown')),
    attempts            smallint    NOT NULL DEFAULT 0,
    provider_message_id text,
    error_code          text,       -- never the address or the text
    created_at          timestamptz NOT NULL DEFAULT now(),
    sent_at             timestamptz,
    UNIQUE (user_id, seq, channel),
    FOREIGN KEY (user_id, seq) REFERENCES notifications (user_id, seq) ON DELETE CASCADE,
    CONSTRAINT sent_has_a_time CHECK ((status = 'sent') = (sent_at IS NOT NULL))
);

-- Sending. No provider offers exactly once, so each channel picks its risk:
--   Claim: UPDATE deliveries SET status = 'sending', attempts = attempts + 1
--          WHERE id = :id AND status = 'pending';
--   If a repeated job finds the row already 'sending', the first try may have
--   gone out. Email and push try again, with the delivery ID as the provider's
--   idempotency key where supported. SMS and WhatsApp cost money, so they become
--   'unknown' and are not sent again.

-- Only choices that differ from the defaults, which live in code.
CREATE TABLE preferences (
    user_id  uuid    NOT NULL,
    category text    NOT NULL CHECK (category IN ('requests', 'bands', 'concerts', 'opportunities',
                                                  'comments', 'messages')),
    channel  text    NOT NULL CHECK (channel IN ('email', 'sms', 'whatsapp', 'push')),
    enabled  boolean NOT NULL,
    PRIMARY KEY (user_id, category, channel),
    -- They cost money, so only confirmations and reminders may use them.
    CONSTRAINT paid_channels_are_limited CHECK (
        NOT enabled OR channel NOT IN ('sms', 'whatsapp') OR category IN ('requests', 'concerts')
    )
);

CREATE TABLE push_subscriptions (
    id         uuid        PRIMARY KEY,
    user_id    uuid        NOT NULL,
    -- Unique per browser. If someone else signs in there, the row moves to them,
    -- so the first person's alerts stop appearing on it.
    -- We send requests to this address, so only known push services are allowed.
    endpoint   text        NOT NULL UNIQUE CHECK (endpoint ~ '^https://' AND char_length(endpoint) <= 1000),
    p256dh     text        NOT NULL,
    auth       text        NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX push_subscriptions_by_user ON push_subscriptions (user_id);

-- A number being checked. Without this, anyone could have texts sent to a
-- stranger's phone.
CREATE TABLE phone_verifications (
    id         uuid        PRIMARY KEY,
    user_id    uuid        NOT NULL UNIQUE,  -- asking again replaces it
    phone      text        NOT NULL CHECK (phone ~ '^\+[1-9][0-9]{6,14}$'),
    channel    text        NOT NULL CHECK (channel IN ('sms', 'whatsapp')),
    code_hash  bytea,      -- set by notify-sender; keyed hash, as codes are short
    attempts   smallint    NOT NULL DEFAULT 0 CHECK (attempts <= 5),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL DEFAULT now() + interval '10 minutes'
);

-- UserDeletionRequested, UserBanned: set is_active = false.
-- UserUnbanned: set is_active = true.
-- UserErased: delete every row holding that user_id.
