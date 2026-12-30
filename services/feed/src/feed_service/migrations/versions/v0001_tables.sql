-- Feed service tables. Also uses outbox_events and processed_events. Everything here can be rebuilt from other services' data.

-- One row per thing that can appear in feeds, however many people see it.
CREATE TABLE feed_items (
    id               uuid        PRIMARY KEY,
    -- A repeated event cannot add a second item.
    source_event_id  uuid        NOT NULL UNIQUE,
    type             text        NOT NULL
                                 CHECK (type IN ('profile_created', 'member_joined', 'video', 'post',
                                                 'concert', 'concert_reminder', 'audition', 'jam', 'news')),
    -- Whose activity it is. Empty for news.
    actor_profile_id uuid,
    subject_type     text        NOT NULL
                                 CHECK (subject_type IN ('profile', 'video', 'post', 'concert',
                                                         'opportunity', 'news_story')),
    subject_id       uuid        NOT NULL,
    -- From the subject's events. An update older than this is ignored.
    subject_version  bigint      NOT NULL DEFAULT 0,
    -- The actor's place, or the story's country. city_key is trimmed and
    -- lowercase, because it is compared and never shown.
    city_key         text,
    country          char(2),
    -- News only, to match readers by genre. IDs from Profile's fixed list.
    genre_ids        uuid[]      NOT NULL DEFAULT '{}',
    -- What is needed to show it. A post holds only its ID: its text and images
    -- come from Social, so a deleted post is never shown from a copy.
    payload          jsonb       NOT NULL DEFAULT '{}',
    -- removed: deleted, closed, or its actor is gone. A cancelled concert stays
    -- active and shows as cancelled. A concert has one active item at most: its
    -- reminder replaces the first one.
    status           text        NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'removed')),
    occurred_at      timestamptz NOT NULL,
    -- Not shown after this: a concert's start, or an audition's closing time.
    expires_at       timestamptz,
    CONSTRAINT only_news_has_no_actor CHECK ((type = 'news') = (actor_profile_id IS NULL))
);

-- To update or remove items when their subject changes.
CREATE INDEX feed_items_by_subject ON feed_items (subject_type, subject_id);
CREATE INDEX feed_items_by_actor ON feed_items (actor_profile_id);
-- Nearby items, merged on read. This is how a new jam pad is found.
CREATE INDEX feed_items_nearby
    ON feed_items (country, city_key, occurred_at DESC) WHERE status = 'active';
-- For places where the city alone has too little.
CREATE INDEX feed_items_in_country
    ON feed_items (country, occurred_at DESC) WHERE status = 'active' AND type <> 'news';
CREATE INDEX feed_items_news
    ON feed_items (occurred_at DESC) WHERE type = 'news' AND status = 'active';

-- Whose followers should see an item. A concert has the concert itself, its
-- venue and every band.
CREATE TABLE feed_item_audiences (
    feed_item_id uuid        NOT NULL REFERENCES feed_items (id),
    target_type  text        NOT NULL CHECK (target_type IN ('profile', 'concert')),
    target_id    uuid        NOT NULL,
    -- Decided once, when the item is created, by comparing the target's
    -- follower count with the follower limit:
    --   fanout: written into each follower's feed_entries
    --   merge:  found when a follower opens the feed
    -- Storing it means the limit can change without losing or doubling items.
    delivery     text        NOT NULL CHECK (delivery IN ('fanout', 'merge')),
    occurred_at  timestamptz NOT NULL,  -- same as the item's
    PRIMARY KEY (feed_item_id, target_type, target_id)
);

CREATE INDEX merged_items_by_target
    ON feed_item_audiences (target_type, target_id, occurred_at DESC) WHERE delivery = 'merge';
-- To fill in recent items for a new follower.
CREATE INDEX items_by_target ON feed_item_audiences (target_type, target_id, occurred_at DESC);

-- The precomputed part of each feed. The primary key keeps an item to one entry
-- per feed, even when several followed bands play the same concert.
--
-- There is no foreign key to feed_items: a million inserts for one celebrity
-- post would each have to lock the same feed_items row.
CREATE TABLE feed_entries (
    owner_profile_id uuid        NOT NULL,
    feed_item_id     uuid        NOT NULL,
    occurred_at      timestamptz NOT NULL,
    PRIMARY KEY (owner_profile_id, feed_item_id)
) PARTITION BY HASH (owner_profile_id);

CREATE INDEX feed_entries_newest ON feed_entries (owner_profile_id, occurred_at DESC);

DO $$
BEGIN
    FOR i IN 0..31 LOOP
        EXECUTE format(
            'CREATE TABLE feed_entries_p%s PARTITION OF feed_entries
             FOR VALUES WITH (MODULUS 32, REMAINDER %s)', lpad(i::text, 2, '0'), i);
    END LOOP;
END $$;

-- A copy of Profile's blocks, from profile.events, used only to leave blocked
-- people out of nearby items. It can be a moment behind, which is acceptable for
-- display. Writes never rely on it. Each row is one direction, so reads check
-- both.
CREATE TABLE viewer_blocks (
    blocker_profile_id uuid NOT NULL,
    blocked_profile_id uuid NOT NULL,
    PRIMARY KEY (blocker_profile_id, blocked_profile_id)
);

CREATE INDEX viewer_blocks_by_blocked ON viewer_blocks (blocked_profile_id);

-- Writing a batch. Repeats do nothing.
--   INSERT INTO feed_entries (owner_profile_id, feed_item_id, occurred_at)
--   SELECT owner, :item, :occurred_at FROM unnest(:owners) AS owner
--   ON CONFLICT DO NOTHING;
--
-- Keeping about 500 per feed: for roughly one owner in fifty per batch, chosen
-- at random, delete everything older than their 500th newest entry.
--
-- FollowAdded:   copy the target's 20 newest fanout items into the new
--                follower's feed.
-- FollowRemoved: delete entries whose item has that target as an audience,
--                unless the owner still follows another of its audiences.
--
-- Reading the followed part:
--   SELECT feed_item_id, occurred_at FROM feed_entries
--   WHERE owner_profile_id = :viewer AND occurred_at < :before
--   ORDER BY occurred_at DESC LIMIT 200;
--
--   SELECT m.feed_item_id, m.occurred_at
--   FROM unnest(:followed_types, :followed_ids) AS f (type, id)
--   CROSS JOIN LATERAL (
--       SELECT feed_item_id, occurred_at FROM feed_item_audiences
--       WHERE target_type = f.type AND target_id = f.id
--         AND delivery = 'merge' AND occurred_at < :before
--       ORDER BY occurred_at DESC LIMIT 50
--   ) AS m;
--
-- then join both to feed_items, keep each item once, and drop items that are
-- removed or expired.
