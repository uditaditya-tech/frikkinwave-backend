-- Opportunity service tables. Also uses outbox_events and processed_events. Profile IDs belong to Profile, so they are plain values.

CREATE TABLE opportunities (
    id                uuid        PRIMARY KEY,
    type              text        NOT NULL CHECK (type IN ('audition', 'jam')),
    -- A band for auditions, a musician for jams. Checked with Profile.
    author_id         uuid        NOT NULL,
    -- Chosen by the browser, so a retry does not post twice.
    client_request_id uuid        NOT NULL,
    title             text        NOT NULL CHECK (char_length(title) BETWEEN 1 AND 120),
    description       text        NOT NULL DEFAULT '' CHECK (char_length(description) <= 4000),
    jampad_id         uuid,
    -- Open means status = 'open' AND closes_at > now(). No job closes it.
    status            text        NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    closes_at         timestamptz NOT NULL,
    version           bigint      NOT NULL DEFAULT 1,
    created_at        timestamptz NOT NULL DEFAULT now(),
    UNIQUE (author_id, client_request_id),
    CONSTRAINT only_jams_suggest_a_jampad CHECK (jampad_id IS NULL OR type = 'jam'),
    CONSTRAINT open_for_90_days_at_most CHECK (closes_at <= created_at + interval '90 days')
);

CREATE INDEX opportunities_by_author ON opportunities (author_id, created_at DESC, id DESC);

CREATE TABLE applications (
    id             uuid        PRIMARY KEY,
    opportunity_id uuid        NOT NULL REFERENCES opportunities (id),
    applicant_id   uuid        NOT NULL,
    message        text        NOT NULL DEFAULT '' CHECK (char_length(message) <= 2000),
    -- applied and shortlisted can change; the rest are final.
    -- cancelled: a block or a deleted account.
    status         text        NOT NULL DEFAULT 'applied'
                               CHECK (status IN ('applied', 'shortlisted', 'selected', 'rejected',
                                                 'withdrawn', 'cancelled')),
    decided_by     uuid,       -- user ID
    decided_at     timestamptz,
    created_at     timestamptz NOT NULL DEFAULT now(),
    -- One for good: withdrawing does not allow a second try.
    UNIQUE (opportunity_id, applicant_id),
    CONSTRAINT decisions_say_who_and_when CHECK (
        (status IN ('selected', 'rejected')) = (decided_at IS NOT NULL)
        AND (decided_at IS NULL) = (decided_by IS NULL)
    )
);

CREATE INDEX applications_by_applicant ON applications (applicant_id, created_at DESC, id DESC);

-- Applying locks the opportunity against closing, so nobody applies to one that
-- closed a moment earlier:
--   SELECT 1 FROM opportunities
--   WHERE id = :id AND status = 'open' AND closes_at > now() FOR SHARE;
--   -- 0 rows: 409
--
-- Two admins deciding at once: the first one wins.
--   UPDATE applications SET status = :new, decided_by = :me, decided_at = now()
--   WHERE id = :id AND status IN ('applied', 'shortlisted');
--   -- 0 rows: 409

-- PDFs are uploaded and checked before applying, so an application never
-- contains a file that later turns out to be broken. One PDF can be used in
-- several applications. Its row and file go when the last of them is withdrawn or
-- cancelled, or when nothing has used it for a day.
CREATE TABLE pdf_uploads (
    id         uuid        PRIMARY KEY,  -- the file ID used by media-worker
    owner_id   uuid        NOT NULL,     -- musician profile
    file_name  text        NOT NULL CHECK (char_length(file_name) BETWEEN 1 AND 200),
    status     text        NOT NULL DEFAULT 'uploading'
                           CHECK (status IN ('uploading', 'checking', 'approved', 'rejected')),
    -- In the private bucket. Never logged, indexed or put in an event other
    -- than media.uploads and media.events.
    object_key text,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT approved_files_have_a_key CHECK ((status = 'approved') = (object_key IS NOT NULL))
);

CREATE INDEX pdf_uploads_by_owner ON pdf_uploads (owner_id, created_at);

CREATE TABLE application_attachments (
    id               uuid     PRIMARY KEY,
    application_id   uuid     NOT NULL REFERENCES applications (id),
    position         smallint NOT NULL CHECK (position BETWEEN 0 AND 9),
    kind             text     NOT NULL CHECK (kind IN ('pdf', 'link', 'youtube')),
    pdf_upload_id    uuid     REFERENCES pdf_uploads (id),
    url              text     CHECK (url ~ '^https://' AND char_length(url) <= 2000),
    youtube_video_id text     CHECK (youtube_video_id ~ '^[A-Za-z0-9_-]{11}$'),
    UNIQUE (application_id, position),
    CONSTRAINT value_matches_kind CHECK (
        (kind = 'pdf') = (pdf_upload_id IS NOT NULL)
        AND (kind = 'link') = (url IS NOT NULL)
        AND (kind = 'youtube') = (youtube_video_id IS NOT NULL)
    )
);

CREATE INDEX attachments_by_pdf ON application_attachments (pdf_upload_id)
    WHERE pdf_upload_id IS NOT NULL;

-- One musician asking another directly, without a jam post.
CREATE TABLE jam_invites (
    id           uuid        PRIMARY KEY,
    inviter_id   uuid        NOT NULL,
    invitee_id   uuid        NOT NULL,
    jampad_id    uuid,       -- a suggestion, not a booking
    message      text        NOT NULL DEFAULT '' CHECK (char_length(message) <= 1000),
    status       text        NOT NULL DEFAULT 'pending'
                             CHECK (status IN ('pending', 'accepted', 'rejected',
                                               'withdrawn', 'expired', 'cancelled')),
    created_at   timestamptz NOT NULL DEFAULT now(),
    expires_at   timestamptz NOT NULL DEFAULT now() + interval '30 days',
    responded_at timestamptz,
    CONSTRAINT nobody_invites_themselves CHECK (inviter_id <> invitee_id),
    CONSTRAINT answers_have_a_time CHECK (
        (status IN ('accepted', 'rejected')) = (responded_at IS NOT NULL)
    )
);

-- One open invite per pair, whoever sent it. An expired invite still marked
-- pending must be closed before a new one is created.
CREATE UNIQUE INDEX one_pending_jam_invite
    ON jam_invites (least(inviter_id, invitee_id), greatest(inviter_id, invitee_id))
    WHERE status = 'pending';
CREATE INDEX jam_invites_by_inviter ON jam_invites (inviter_id, created_at DESC, id DESC);
CREATE INDEX jam_invites_by_invitee ON jam_invites (invitee_id, created_at DESC, id DESC);

-- Profiles nobody may act as or deal with, from profile.events (decision 0024).
-- hidden can be undone, so it changes nothing: things are only left out when shown.
CREATE TABLE unavailable_profiles (
    profile_id uuid        PRIMARY KEY,
    status     text        NOT NULL CHECK (status IN ('hidden', 'inactive', 'deleted')),
    version    bigint      NOT NULL,  -- ignore events older than this
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- A copy of Profile's blocks, so that an application or invite cannot slip past one
-- (decision 0023).
CREATE TABLE blocks (
    blocker_profile_id uuid NOT NULL,
    blocked_profile_id uuid NOT NULL,
    PRIMARY KEY (blocker_profile_id, blocked_profile_id)
);
CREATE INDEX blocks_by_blocked ON blocks (blocked_profile_id);

-- From profile.events:
--   ProfileBlocked: cancel undecided applications and pending jam invites
--     between the two.
--   Author deleted or inactive: close their opportunities, and cancel the
--     applications they have not decided.
--   Musician deleted: cancel their undecided applications and pending jam invites,
--     and erase their messages, links and PDFs.
