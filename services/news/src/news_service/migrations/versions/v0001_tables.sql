-- News service tables. Also uses outbox_events from _shared.sql. News has no
-- public API: stories are seen through Feed and Search.

-- Publishers. Each is added when its first article arrives (decision 0032).
CREATE TABLE news_sources (
    id         uuid        PRIMARY KEY,
    domain     text        NOT NULL UNIQUE CHECK (domain ~ '^[a-z0-9.-]+$'),
    name       text        NOT NULL CHECK (char_length(name) BETWEEN 1 AND 100),
    -- Turned off by hand. Its articles are then ignored.
    is_enabled boolean     NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE news_stories (
    id           uuid        PRIMARY KEY,
    -- The first source's own headline.
    headline     text        NOT NULL CHECK (char_length(headline) BETWEEN 1 AND 300),
    category     text        NOT NULL CHECK (category IN ('release', 'tour', 'festival', 'award',
                                                          'people', 'industry', 'other')),
    artist_names text[]      NOT NULL DEFAULT '{}',
    country      char(2)     CHECK (country ~ '^[A-Z]{2}$'),
    event_on     date,
    status       text        NOT NULL DEFAULT 'published' CHECK (status IN ('published', 'removed')),
    version      bigint      NOT NULL DEFAULT 1,
    published_at timestamptz NOT NULL,
    expires_at   timestamptz NOT NULL,
    CONSTRAINT expires_after_publishing CHECK (expires_at > published_at)
);

CREATE INDEX recent_stories ON news_stories (published_at DESC) WHERE status = 'published';

-- The article's text is never stored. Its summary is read, used and dropped. A
-- later attempt has only the title, unless the article is delivered again.
CREATE TABLE news_articles (
    id           uuid        PRIMARY KEY,
    source_id    uuid        NOT NULL REFERENCES news_sources (id),
    -- Without tracking parameters, so the same article is recognised again.
    url          text        NOT NULL UNIQUE CHECK (url ~ '^https://' AND char_length(url) <= 2000),
    title        text        NOT NULL CHECK (char_length(title) BETWEEN 1 AND 300),
    published_at timestamptz NOT NULL,
    -- new:     not finished yet, tried again next run
    -- done:    part of a story
    -- skipped: not about music, or failed 3 times
    status       text        NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'done', 'skipped')),
    attempts     smallint    NOT NULL DEFAULT 0,
    story_id     uuid        REFERENCES news_stories (id),
    -- For grouping. Compared in memory with the last 3 days, a few hundred
    -- articles, which needs no vector database. Emptied after that.
    embedding    real[],
    CONSTRAINT done_means_in_a_story CHECK ((status = 'done') = (story_id IS NOT NULL))
);

CREATE INDEX news_articles_by_story ON news_articles (story_id);
CREATE INDEX unfinished_articles ON news_articles (published_at) WHERE status = 'new';
CREATE INDEX recent_articles ON news_articles (published_at DESC) WHERE status = 'done';

-- Genre IDs come from contracts/catalog/genres.yaml.
CREATE TABLE news_story_genres (
    story_id uuid NOT NULL REFERENCES news_stories (id),
    genre_id uuid NOT NULL,
    PRIMARY KEY (story_id, genre_id)
);

-- news-job takes this lock first and leaves if another run holds it, so two runs
-- never make two stories out of one:
--   SELECT pg_try_advisory_lock(hashtext('news-job'));
-- It works on the connection that holds the lock, so losing one ends the other.
-- The job connects to Postgres directly for this. PgBouncer hands the connection
-- to someone else after each transaction, and the lock would go with it.
--
-- Each article is finished in its own transaction: join or create the story, set
-- the article to done, and add the event to outbox_events. A crash loses at most
-- the article in progress, which is still 'new'.
