-- Reporting tables. They live in Social's database, because most reported things
-- are posts and comments, which Social can remove by itself.
--
-- Moderators are a short list of user IDs in Social's settings, not a column or
-- a role. It is checked on every request.

-- Everything reported about one thing, handled together.
CREATE TABLE report_cases (
    id               uuid        PRIMARY KEY,
    target_type      text        NOT NULL CHECK (target_type IN ('post', 'comment', 'profile')),
    target_id        uuid        NOT NULL,
    -- Who wrote it; for a profile, the profile itself.
    owner_profile_id uuid        NOT NULL,
    -- What it said when first reported, so deleting it does not hide it from
    -- moderators: {"text": ..., "images": [public file, ...]}. Cleared if the case is
    -- dismissed or the owner is erased. A deleted post keeps its image files while
    -- its case is open.
    evidence         jsonb,
    status           text        NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    report_count     integer     NOT NULL DEFAULT 0,
    created_at       timestamptz NOT NULL DEFAULT now(),
    closed_at        timestamptz,
    CONSTRAINT closed_cases_have_a_time CHECK ((status = 'closed') = (closed_at IS NOT NULL))
);

-- A report after a case is closed opens a new one.
CREATE UNIQUE INDEX one_open_case_per_target
    ON report_cases (target_type, target_id) WHERE status = 'open';
CREATE INDEX cases_by_time ON report_cases (status, created_at, id);
CREATE INDEX cases_by_target ON report_cases (target_type, target_id);
CREATE INDEX cases_by_owner ON report_cases (owner_profile_id);

CREATE TABLE reports (
    case_id          uuid        NOT NULL REFERENCES report_cases (id),
    -- Never shown to anyone, not even moderators, and never logged.
    reporter_user_id uuid        NOT NULL,
    reason           text        NOT NULL
                                 CHECK (reason IN ('spam', 'harassment', 'hate', 'sexual', 'violence',
                                                   'impersonation', 'illegal', 'other')),
    note             text        NOT NULL DEFAULT '' CHECK (char_length(note) <= 1000),
    created_at       timestamptz NOT NULL DEFAULT now(),
    -- One person counts once per case.
    PRIMARY KEY (case_id, reporter_user_id)
);

CREATE INDEX reports_by_reporter ON reports (reporter_user_id, created_at);

-- A permanent record. Rows are only added; the trigger below refuses anything else.
CREATE TABLE moderation_actions (
    id                uuid        PRIMARY KEY,
    case_id           uuid        NOT NULL REFERENCES report_cases (id),
    moderator_user_id uuid        NOT NULL,
    action            text        NOT NULL
                                  CHECK (action IN ('dismiss', 'remove_content', 'hide_profile', 'ban_user',
                                                    'lift_hide', 'lift_ban')),
    -- The banned user, or the hidden profile.
    subject_id        uuid,
    -- The action this one undoes. Unique, so it is undone at most once.
    undoes_action_id  uuid        UNIQUE REFERENCES moderation_actions (id),
    note              text        NOT NULL DEFAULT '' CHECK (char_length(note) <= 1000),
    created_at        timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT subject_when_needed CHECK (
        (action IN ('hide_profile', 'ban_user', 'lift_hide', 'lift_ban')) = (subject_id IS NOT NULL)
    ),
    CONSTRAINT lifting_undoes_something CHECK (
        (action IN ('lift_hide', 'lift_ban')) = (undoes_action_id IS NOT NULL)
    )
);

-- One decision per case. Undoing is the only thing that may follow it.
CREATE UNIQUE INDEX one_decision_per_case
    ON moderation_actions (case_id) WHERE undoes_action_id IS NULL;
CREATE INDEX actions_by_time ON moderation_actions (created_at DESC, id DESC);
CREATE INDEX actions_by_subject ON moderation_actions (subject_id);

CREATE FUNCTION refuse_changes() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'moderation_actions is a permanent record' USING ERRCODE = 'restrict_violation';
END $$;
CREATE TRIGGER actions_are_permanent
    BEFORE UPDATE OR DELETE OR TRUNCATE ON moderation_actions
    FOR EACH STATEMENT EXECUTE FUNCTION refuse_changes();

-- Reporting:
--   INSERT INTO report_cases (...) VALUES (...)
--   ON CONFLICT (target_type, target_id) WHERE status = 'open' DO NOTHING;
--   SELECT id FROM report_cases
--   WHERE target_type = :type AND target_id = :id AND status = 'open' FOR UPDATE;
--   -- no row: a moderator closed it just now. Start again.
--   INSERT INTO reports (...) ON CONFLICT DO NOTHING;
--   -- 1 row: report_count = report_count + 1
--
-- Deciding:
--   UPDATE report_cases SET status = 'closed', closed_at = now()
--   WHERE id = :id AND status = 'open';
--   -- 0 rows: another moderator was first. 409.
--   then, in the same transaction, insert the action, remove the post or
--   comment if chosen, and add any event to outbox_events.
