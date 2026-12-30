-- Concert service tables. Also uses outbox_events and processed_events. Venue and band IDs belong to Profile, so they are plain values.

CREATE TABLE concerts (
    id                uuid        PRIMARY KEY,
    venue_id          uuid        NOT NULL,
    -- Chosen by the browser, so a retry does not announce the concert twice.
    client_request_id uuid        NOT NULL,
    title             text        NOT NULL CHECK (char_length(title) BETWEEN 1 AND 120),
    description       text        NOT NULL DEFAULT '' CHECK (char_length(description) <= 4000),
    starts_at         timestamptz NOT NULL,
    -- IANA name. starts_at alone cannot say what the clock at the venue shows.
    time_zone         text        NOT NULL,
    -- "Finished" is not stored: it means scheduled with starts_at in the past.
    status            text        NOT NULL DEFAULT 'scheduled'
                                  CHECK (status IN ('scheduled', 'cancelled')),
    -- The starts_at that a reminder was last sent for, or that needs none because
    -- the concert was announced less than 24 hours before.
    reminded_for      timestamptz,
    version           bigint      NOT NULL DEFAULT 1,
    created_at        timestamptz NOT NULL DEFAULT now(),
    UNIQUE (venue_id, client_request_id)
);

CREATE INDEX concerts_by_venue ON concerts (venue_id, starts_at);
CREATE INDEX scheduled_concerts_by_start ON concerts (starts_at) WHERE status = 'scheduled';

-- Every line-up change locks the concert row first and raises its version. A
-- venue saving an old copy of the line-up gets a conflict instead of putting
-- back a band that has just withdrawn.
CREATE TABLE concert_performers (
    concert_id uuid        NOT NULL REFERENCES concerts (id),
    band_id    uuid        NOT NULL,
    slot_order smallint    NOT NULL CHECK (slot_order BETWEEN 0 AND 49),
    added_at   timestamptz NOT NULL DEFAULT now(),
    removed_at timestamptz,
    -- A band that withdrew cannot be added back by the venue.
    removed_by text        CHECK (removed_by IN ('venue', 'band', 'system')),
    PRIMARY KEY (concert_id, band_id),
    CONSTRAINT removals_say_who CHECK ((removed_at IS NULL) = (removed_by IS NULL))
);

CREATE INDEX concerts_by_band ON concert_performers (band_id) WHERE removed_at IS NULL;

-- Profiles nobody may act as or add, from profile.events (decision 0024).
-- hidden can be undone, so nothing is changed for it: the venue's concerts, or the
-- band's name on a line-up, are only left out when shown. inactive is a band without
-- members, which is final.
CREATE TABLE unavailable_profiles (
    profile_id uuid        PRIMARY KEY,
    status     text        NOT NULL CHECK (status IN ('hidden', 'inactive', 'deleted')),
    version    bigint      NOT NULL,  -- ignore events older than this
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- When a venue is deleted, its future concerts are cancelled. When a band becomes
-- inactive or is deleted, it is removed from future line-ups with removed_by =
-- 'system'. Past concerts are kept. reminders.py sends the reminders.
