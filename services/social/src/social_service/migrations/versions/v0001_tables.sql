-- Social service tables. Also uses outbox_events and processed_events from
-- _shared.sql. Profile, concert and news IDs belong to other services, so they
-- are plain values, not foreign keys.

CREATE TABLE posts (
    id                uuid        PRIMARY KEY,
    author_profile_id uuid        NOT NULL,
    caption           text        NOT NULL DEFAULT '' CHECK (char_length(caption) <= 2000),
    -- uploading:  the browser is still sending images
    -- processing: media-worker is checking them
    -- published:  every image was approved
    -- rejected:   at least one was not
    -- Only published posts are visible to anyone but the author.
    status            text        NOT NULL DEFAULT 'uploading'
                                  CHECK (status IN ('uploading', 'processing', 'published', 'rejected')),
    created_at        timestamptz NOT NULL DEFAULT now(),
    published_at      timestamptz,
    deleted_at        timestamptz,
    CONSTRAINT published_posts_have_a_time CHECK ((status = 'published') = (published_at IS NOT NULL))
);

CREATE INDEX visible_posts_by_author
    ON posts (author_profile_id, published_at DESC, id DESC)
    WHERE status = 'published' AND deleted_at IS NULL;

-- Posts whose images never came are removed after two days.
CREATE INDEX unfinished_posts ON posts (created_at) WHERE status = 'uploading';

CREATE TABLE post_images (
    id            uuid      PRIMARY KEY,  -- the file ID used by media-worker
    post_id       uuid      NOT NULL REFERENCES posts (id) ON DELETE CASCADE,
    position      smallint  NOT NULL CHECK (position BETWEEN 0 AND 9),
    content_type  text      NOT NULL CHECK (content_type IN ('image/jpeg', 'image/png', 'image/webp')),
    status        text      NOT NULL DEFAULT 'pending'
                            CHECK (status IN ('pending', 'approved', 'rejected')),
    reject_reason text      CHECK (reject_reason IN ('invalid_file', 'moderation')),
    image_key     text,
    widths        integer[],
    width         integer,
    height        integer,
    UNIQUE (post_id, position),
    CONSTRAINT approved_images_are_complete CHECK (
        (status = 'approved') = (image_key IS NOT NULL)
        AND num_nulls(image_key, widths, width, height) IN (0, 4)
    ),
    CONSTRAINT rejected_images_say_why CHECK ((status = 'rejected') = (reject_reason IS NOT NULL))
);

-- Handling a media result. Two images of one post can finish at the same time
-- in different consumers. Without the lock each sees the other still pending,
-- and the post is never published.
--
--   BEGIN;
--   SELECT status FROM posts WHERE id = :post_id FOR UPDATE;
--   UPDATE post_images SET status = 'approved', ... WHERE id = :file_id AND status = 'pending';
--   -- 0 rows: a repeat. Stop here.
--   UPDATE posts SET status = 'published', published_at = clock_timestamp()
--   WHERE id = :post_id AND status = 'processing' AND deleted_at IS NULL
--     AND NOT EXISTS (SELECT 1 FROM post_images WHERE post_id = :post_id AND status <> 'approved');
--   -- 1 row: insert PostPublished into outbox_events
--   COMMIT;
--
-- A rejected image sets the post to rejected in the same way.

-- A ProfileBlocked event removes any follow between the two, both ways.
-- Unblocking does not bring them back.
CREATE TABLE follows (
    follower_profile_id uuid        NOT NULL,
    target_type         text        NOT NULL CHECK (target_type IN ('profile', 'concert')),
    target_id           uuid        NOT NULL,
    created_at          timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (follower_profile_id, target_type, target_id),
    CONSTRAINT nobody_follows_themselves CHECK (target_type <> 'profile' OR target_id <> follower_profile_id)
);

-- Fan-out reads a million followers in pages straight from this index.
CREATE INDEX followers_by_target ON follows (target_type, target_id, follower_profile_id);

CREATE TABLE likes (
    profile_id  uuid        NOT NULL,
    target_type text        NOT NULL CHECK (target_type IN ('post', 'concert', 'news_story')),
    target_id   uuid        NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (profile_id, target_type, target_id)
);

-- Both counters are written only by counter-worker, one batch at a time, so a
-- viral post never queues thousands of updates on one row.
-- There is no CHECK (count >= 0): an unlike can be counted before its like, so
-- a count can dip below zero for a moment. Readers show 0 instead.
CREATE TABLE like_counts (
    target_type text   NOT NULL,
    target_id   uuid   NOT NULL,
    count       bigint NOT NULL,
    PRIMARY KEY (target_type, target_id)
);

CREATE TABLE follower_counts (
    target_type text   NOT NULL,
    target_id   uuid   NOT NULL,
    count       bigint NOT NULL,
    PRIMARY KEY (target_type, target_id)
);

-- Counting a batch, all in one transaction:
--   1. Insert every event ID into processed_events with ON CONFLICT DO NOTHING
--      RETURNING event_id. Only the returned events are counted.
--   2. Add up the deltas for each target.
--   3. Upsert the counts in (target_type, target_id) order. A fixed order stops
--      two workers from deadlocking.

CREATE TABLE comments (
    id                uuid        PRIMARY KEY,
    target_type       text        NOT NULL CHECK (target_type IN ('post', 'concert', 'news_story')),
    target_id         uuid        NOT NULL,
    author_profile_id uuid        NOT NULL,
    -- Chosen by the browser, so a retry does not post twice.
    client_comment_id uuid        NOT NULL,
    body              text        NOT NULL CHECK (char_length(body) <= 2000),
    created_at        timestamptz NOT NULL DEFAULT now(),
    deleted_at        timestamptz,
    UNIQUE (author_profile_id, client_comment_id),
    CONSTRAINT deleted_comments_are_blank CHECK ((deleted_at IS NOT NULL) = (body = ''))
);

CREATE INDEX visible_comments_by_target
    ON comments (target_type, target_id, created_at DESC, id DESC) WHERE deleted_at IS NULL;
CREATE INDEX comments_by_author ON comments (author_profile_id);

-- Profiles that are hidden or deleted, from profile.events. Reads leave out
-- their posts and comments, so hiding someone changes one row, not thousands.
-- When a profile is deleted, its posts, comments, follows and likes are erased.
CREATE TABLE unavailable_profiles (
    profile_id uuid        PRIMARY KEY,
    status     text        NOT NULL CHECK (status IN ('hidden', 'deleted')),
    version    bigint      NOT NULL,  -- ignore events older than this
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- Who has blocked whom, from profile.events. Profile is asked before every follow,
-- but a block can happen between its answer and our insert. This copy closes that gap.
CREATE TABLE blocks (
    blocker_profile_id uuid NOT NULL,
    blocked_profile_id uuid NOT NULL,
    PRIMARY KEY (blocker_profile_id, blocked_profile_id)
);
CREATE INDEX blocks_by_blocked ON blocks (blocked_profile_id);

-- Concerts and news stories that exist, from concert.events and news.events, so
-- nobody can like something made up. A cancelled concert stays. A news story that
-- was taken down goes.
CREATE TABLE known_targets (
    target_type text NOT NULL CHECK (target_type IN ('concert', 'news_story')),
    target_id   uuid NOT NULL,
    PRIMARY KEY (target_type, target_id)
);
