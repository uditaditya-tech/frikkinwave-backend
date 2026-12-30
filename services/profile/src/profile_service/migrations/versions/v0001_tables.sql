-- Profile service tables. Also uses outbox_events and processed_events from
-- _shared.sql. User IDs belong to Auth, so they are plain values, not foreign keys.
--
-- Lock order, to avoid deadlocks: the bands row, then profiles, then the rest.
-- Every membership change, membership request and block that involves a band
-- locks that band's row first.
-- What happens to a user takes an advisory lock on the user before any of these.

CREATE TABLE profiles (
    id                uuid        PRIMARY KEY,
    type              text        NOT NULL CHECK (type IN ('musician', 'band', 'jampad', 'venue')),
    handle            text        NOT NULL UNIQUE CHECK (handle ~ '^[a-z0-9_]{3,30}$'),
    owner_user_id     uuid,
    display_name      text        NOT NULL CHECK (char_length(display_name) BETWEEN 1 AND 80),
    bio               text        NOT NULL DEFAULT '' CHECK (char_length(bio) <= 2000),
    -- Set only after media-worker approves the image. A prefix: each size is
    -- "<avatar_key>/<width>.webp".
    avatar_key        text,
    -- The newest upload still being checked. A result for any other upload is
    -- ignored, so late or repeated results cannot replace a newer avatar.
    pending_avatar_id uuid,
    city              text        NOT NULL,
    country           char(2)     NOT NULL CHECK (country ~ '^[A-Z]{2}$'),
    status            text        NOT NULL DEFAULT 'active'
                                  CHECK (status IN ('active', 'inactive', 'hidden', 'deleted')),
    -- Why it is hidden. There can be several, and it is shown again only when
    -- none is left, so lifting a ban does not undo a moderator's decision. A band
    -- without members then becomes inactive, anything else active.
    hidden_reasons    text[]      NOT NULL DEFAULT '{}'
                                  CHECK (hidden_reasons <@ ARRAY['owner_deleting', 'owner_banned', 'moderator']),
    -- Rises with every change that publishes an event, including membership.
    -- Used for edit conflicts and as aggregate_version.
    version           bigint      NOT NULL DEFAULT 1,
    created_at        timestamptz NOT NULL DEFAULT now(),

    -- Bands are run by their admins, so they alone have no owner.
    CONSTRAINT only_bands_have_no_owner CHECK ((type = 'band') = (owner_user_id IS NULL)),
    CONSTRAINT hidden_has_a_reason CHECK ((status = 'hidden') = (cardinality(hidden_reasons) > 0)),
    -- Target of the subtype foreign keys below.
    UNIQUE (id, type)
);

CREATE UNIQUE INDEX one_musician_per_user
    ON profiles (owner_user_id) WHERE type = 'musician';
CREATE INDEX profiles_by_owner ON profiles (owner_user_id);

-- Subtypes. The fixed type column makes it impossible to attach, say, venue
-- details to a band.

CREATE TABLE musicians (
    profile_id       uuid     PRIMARY KEY,
    type             text     NOT NULL DEFAULT 'musician' CHECK (type = 'musician'),
    experience_years smallint CHECK (experience_years BETWEEN 0 AND 100),
    FOREIGN KEY (profile_id, type) REFERENCES profiles (id, type)
);

CREATE TABLE bands (
    profile_id            uuid    PRIMARY KEY,
    type                  text    NOT NULL DEFAULT 'band' CHECK (type = 'band'),
    formed_on             date,
    show_past_members     boolean NOT NULL DEFAULT false,
    accepts_join_requests boolean NOT NULL DEFAULT true,
    FOREIGN KEY (profile_id, type) REFERENCES profiles (id, type)
);

CREATE TABLE jampads (
    profile_id        uuid             PRIMARY KEY,
    type              text             NOT NULL DEFAULT 'jampad' CHECK (type = 'jampad'),
    area              text             NOT NULL,  -- always public
    -- May be a home: address and exact position leave this service only when
    -- is_address_public is true, or when the owner is asking.
    address           text             NOT NULL,
    lat               double precision NOT NULL CHECK (lat BETWEEN -90 AND 90),
    lng               double precision NOT NULL CHECK (lng BETWEEN -180 AND 180),
    is_address_public boolean          NOT NULL DEFAULT false,
    hourly_rate       numeric(10, 2)   CHECK (hourly_rate >= 0),
    currency          char(3)          CHECK (currency ~ '^[A-Z]{3}$'),
    capacity          integer          CHECK (capacity > 0),
    CONSTRAINT rate_has_currency CHECK ((hourly_rate IS NULL) = (currency IS NULL)),
    FOREIGN KEY (profile_id, type) REFERENCES profiles (id, type)
);

CREATE TABLE venues (
    profile_id uuid             PRIMARY KEY,
    type       text             NOT NULL DEFAULT 'venue' CHECK (type = 'venue'),
    address    text             NOT NULL,
    lat        double precision NOT NULL CHECK (lat BETWEEN -90 AND 90),
    lng        double precision NOT NULL CHECK (lng BETWEEN -180 AND 180),
    capacity   integer          CHECK (capacity > 0),
    FOREIGN KEY (profile_id, type) REFERENCES profiles (id, type)
);

-- Fixed lists, filled by a migration from contracts/catalog/.

CREATE TABLE instruments (
    id   uuid PRIMARY KEY,
    name text NOT NULL UNIQUE
);

CREATE TABLE genres (
    id   uuid PRIMARY KEY,
    name text NOT NULL UNIQUE
);

CREATE TABLE musician_instruments (
    musician_id   uuid NOT NULL REFERENCES musicians (profile_id),
    instrument_id uuid NOT NULL REFERENCES instruments (id),
    skill_level   text NOT NULL
                  CHECK (skill_level IN ('beginner', 'intermediate', 'advanced', 'professional')),
    PRIMARY KEY (musician_id, instrument_id)
);

CREATE TABLE profile_genres (
    profile_id uuid NOT NULL REFERENCES profiles (id),
    genre_id   uuid NOT NULL REFERENCES genres (id),
    PRIMARY KEY (profile_id, genre_id)
);

CREATE TABLE profile_videos (
    id               uuid        PRIMARY KEY,
    profile_id       uuid        NOT NULL REFERENCES musicians (profile_id),
    youtube_video_id text        NOT NULL CHECK (youtube_video_id ~ '^[A-Za-z0-9_-]{11}$'),
    title            text        NOT NULL CHECK (char_length(title) BETWEEN 1 AND 200),
    share_to_feed    boolean     NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (profile_id, youtube_video_id)
);

-- One row per stay. Leaving fills left_at; rejoining adds a new row.
-- Both times use clock_timestamp() after taking the band lock. now() is the
-- transaction's start, so a removal that waited for a join to finish would be
-- dated before that join.
CREATE TABLE band_members (
    id          uuid        PRIMARY KEY,
    band_id     uuid        NOT NULL REFERENCES bands (profile_id),
    musician_id uuid        NOT NULL REFERENCES musicians (profile_id),
    is_admin    boolean     NOT NULL DEFAULT false,
    joined_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
    left_at     timestamptz,
    CONSTRAINT leaves_after_joining CHECK (left_at >= joined_at),
    CONSTRAINT past_members_are_not_admins CHECK (left_at IS NULL OR NOT is_admin)
);

CREATE UNIQUE INDEX one_active_membership
    ON band_members (band_id, musician_id) WHERE left_at IS NULL;
CREATE INDEX band_members_by_musician ON band_members (musician_id);
CREATE INDEX band_members_by_band ON band_members (band_id, joined_at);

-- What the member plays in this band. No rows means a non-playing member.
CREATE TABLE band_member_instruments (
    band_member_id uuid NOT NULL REFERENCES band_members (id),
    instrument_id  uuid NOT NULL REFERENCES instruments (id),
    PRIMARY KEY (band_member_id, instrument_id)
);

CREATE TABLE membership_requests (
    id                    uuid        PRIMARY KEY,
    band_id               uuid        NOT NULL REFERENCES bands (profile_id),
    musician_id           uuid        NOT NULL REFERENCES musicians (profile_id),
    -- invite and past_member: the band asks, the musician answers.
    -- join_request: the musician asks, any band admin answers.
    kind                  text        NOT NULL CHECK (kind IN ('invite', 'join_request', 'past_member')),
    status                text        NOT NULL DEFAULT 'pending'
                                      CHECK (status IN ('pending', 'accepted', 'rejected',
                                                        'withdrawn', 'expired', 'cancelled')),
    created_by            uuid        NOT NULL,  -- user ID
    responded_by          uuid,                  -- user ID
    created_at            timestamptz NOT NULL DEFAULT now(),
    expires_at            timestamptz NOT NULL DEFAULT now() + interval '30 days',
    responded_at          timestamptz,
    -- Set when an audition produced this invite. Unique, so a repeated event
    -- cannot invite twice.
    source_application_id uuid        UNIQUE,
    -- The period the band claims, for past_member only.
    past_joined_on        date,
    past_left_on          date,

    CONSTRAINT answered_requests_say_who_and_when CHECK (
        (status IN ('accepted', 'rejected')) = (responded_at IS NOT NULL)
        AND (responded_at IS NULL) = (responded_by IS NULL)
    ),
    CONSTRAINT only_past_members_have_dates CHECK (
        (kind = 'past_member') = (past_joined_on IS NOT NULL)
        AND (past_joined_on IS NULL) = (past_left_on IS NULL)
        AND (past_joined_on IS NULL OR past_left_on >= past_joined_on)
    ),
    CONSTRAINT only_invites_come_from_auditions CHECK (
        source_application_id IS NULL OR kind = 'invite'
    )
);

-- An invite and a join request share one slot: creating the second accepts the
-- first. Listing a past member is a separate question with its own slot.
CREATE UNIQUE INDEX one_pending_request
    ON membership_requests (band_id, musician_id)
    WHERE status = 'pending' AND kind <> 'past_member';
CREATE UNIQUE INDEX one_pending_past_member_request
    ON membership_requests (band_id, musician_id)
    WHERE status = 'pending' AND kind = 'past_member';

-- For the 30-day wait after a rejected join request.
CREATE INDEX rejected_join_requests
    ON membership_requests (band_id, musician_id, responded_at)
    WHERE status = 'rejected' AND kind = 'join_request';
CREATE INDEX requests_by_musician ON membership_requests (musician_id, created_at DESC);
CREATE INDEX requests_by_band ON membership_requests (band_id, created_at DESC);

CREATE TABLE blocks (
    blocker_profile_id uuid        NOT NULL REFERENCES profiles (id),
    blocked_profile_id uuid        NOT NULL REFERENCES profiles (id),
    created_at         timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (blocker_profile_id, blocked_profile_id),
    CHECK (blocker_profile_id <> blocked_profile_id)
);

CREATE INDEX blocks_by_blocked ON blocks (blocked_profile_id);

-- Users whose account is banned or being deleted. Their access token still works for
-- up to 15 minutes, and without this they could create a profile that nothing hides.
CREATE TABLE unavailable_users (
    user_id uuid PRIMARY KEY,
    reason  text NOT NULL CHECK (reason IN ('owner_deleting', 'owner_banned'))
);
