-- Each service's first migration creates these in its own database. They are never
-- shared between services; only the design is.
--
-- Never edit this file, because databases already hold it. A change is a new file
-- and a new migration in every service.

-- In every service that publishes events.
-- Written in the same transaction as the change it announces.
CREATE TABLE outbox_events (
    id           uuid        PRIMARY KEY,
    -- The relay publishes in this order. created_at cannot be used: now() is
    -- the transaction's start time, so a transaction that waited for a lock can
    -- carry an earlier time than the one it waited for.
    -- Order is only guaranteed per key, and only because a writer holds the
    -- aggregate's row lock before it inserts here.
    position     bigint      GENERATED ALWAYS AS IDENTITY UNIQUE,
    topic        text        NOT NULL,
    key          text        NOT NULL,
    type         text        NOT NULL,  -- name of the oneof field, for debugging
    payload      bytea       NOT NULL,  -- serialized protobuf
    created_at   timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz
);

CREATE INDEX outbox_unpublished
    ON outbox_events (position) WHERE published_at IS NULL;
-- Published rows are deleted after 7 days.
CREATE INDEX outbox_published
    ON outbox_events (published_at) WHERE published_at IS NOT NULL;

-- In every service that consumes events, unless a unique key already makes a
-- repeat harmless. Inserted in the same transaction as the event's effect.
CREATE TABLE processed_events (
    consumer     text        NOT NULL,
    event_id     uuid        NOT NULL,
    processed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (consumer, event_id)
);
-- Deleted after 14 days, which must stay longer than any topic's retention.
CREATE INDEX processed_events_by_time ON processed_events (processed_at);
