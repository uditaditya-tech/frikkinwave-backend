-- Notification service tables. The event tables are created by the same migration.

-- Copies of other services' facts, kept up to date from events, so an alert needs no
-- calls. They only decide who to tell and what to call people, never who may do
-- something. A removed admin might get one last alert, but opening it still goes
-- through a real permission check.

-- One row per user who was ever told something.
CREATE TABLE recipients (
    user_id  uuid   PRIMARY KEY,
    -- The newest notification's number. Taken by locking this row.
    last_seq bigint NOT NULL DEFAULT 0
);

-- From profile.events. A deleted profile stays, without its name, so that it is not
-- mistaken for one we have not heard of yet.
CREATE TABLE known_profiles (
    profile_id   uuid   PRIMARY KEY,
    display_name text   NOT NULL,
    status       text   NOT NULL CHECK (status IN ('active', 'inactive', 'hidden', 'deleted')),
    version      bigint NOT NULL,  -- ignore older events
    CONSTRAINT deleted_profiles_have_no_name CHECK (status <> 'deleted' OR display_name = '')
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
CREATE INDEX followed_concerts ON concert_followers (profile_id);

-- One row per person told. Everything the browser shows comes from here.
CREATE TABLE notifications (
    user_id          uuid        NOT NULL,
    -- Counts up for each person, in the order rows become visible, so a browser
    -- that reconnects with its last number misses nothing. A shared sequence
    -- would not do: 11 can be committed before 10.
    seq              bigint      NOT NULL,
    type             text        NOT NULL,  -- see notification.yaml
    -- Which of the user's profiles it is about.
    profile_id       uuid        NOT NULL,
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
    -- A repeated event tells nobody twice. The profile is part of it, because one
    -- person may run two bands that are both added to a concert.
    UNIQUE (source_event_id, user_id, type, profile_id)
);

CREATE UNIQUE INDEX one_unread_per_key
    ON notifications (user_id, collapse_key) WHERE read_at IS NULL AND collapse_key IS NOT NULL;
CREATE INDEX unread_notifications ON notifications (user_id, seq DESC) WHERE read_at IS NULL;
-- Deleted after 90 days.
CREATE INDEX notifications_by_age ON notifications (created_at);

-- Adding notifications for a batch of up to 1000 people:
--   1. SELECT ... FROM recipients WHERE user_id = ANY(:ids) ORDER BY user_id FOR UPDATE;
--      The fixed order stops two workers from deadlocking.
--   2. Leave out anyone who already has this event, or an unread row with this
--      collapse_key.
--   3. Insert with seq = last_seq + 1, and update last_seq.
--   4. Commit, then publish each user's new seq on their Redis channel.
