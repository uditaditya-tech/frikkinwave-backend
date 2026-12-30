# Schema notes

Column-level designs agreed during planning. They are the starting point for step 1, not finished migrations. IDs are UUIDs unless noted. References across services are plain IDs, not foreign keys.

## Auth
The final design is `services/auth/src/auth_service/migrations/versions/v0001_tables.sql`, which replaces this listing.
```sql
users       (id PK, email, created_at)
identities  (provider, provider_user_id, user_id FK, PRIMARY KEY (provider, provider_user_id))
sessions    (id PK, user_id FK, refresh_token_hash, expires_at, revoked_at)
```
Identify people by Google's `sub`, never by email.

## Profile
The final design is `services/profile/src/profile_service/migrations/versions/v0001_tables.sql`, which replaces the table listing below. The two transactions that follow it still apply.
```sql
profiles    (id PK, type, handle UNIQUE, owner_user_id NULL, display_name, bio,
             avatar_key, city, country, status, version, created_at)
             -- owner_user_id is NULL for bands
musicians   (profile_id PK, experience_years)
bands       (profile_id PK, formed_on, show_past_members, accepts_join_requests)
jampads     (profile_id PK, area, address, lat, lng, hourly_rate, capacity)
venues      (profile_id PK, address, lat, lng, capacity)

band_members (id PK, band_id, musician_id, is_admin, joined_at, left_at)
band_member_instruments (band_member_id, instrument_id, PRIMARY KEY (band_member_id, instrument_id))

membership_requests (id PK, band_id, musician_id, direction, status, created_by,
                     responded_by, created_at, expires_at, responded_at)

instruments (id PK, name UNIQUE)
genres      (id PK, name UNIQUE)
musician_instruments (musician_id, instrument_id, skill_level)
profile_genres       (profile_id, genre_id)
profile_videos       (id PK, profile_id, youtube_video_id, title, share_to_feed)
blocks      (blocker_profile_id, blocked_profile_id)

CREATE UNIQUE INDEX one_musician_per_user
  ON profiles (owner_user_id) WHERE type = 'musician';
CREATE UNIQUE INDEX one_active_membership
  ON band_members (band_id, musician_id) WHERE left_at IS NULL;
CREATE UNIQUE INDEX one_pending_request
  ON membership_requests (band_id, musician_id) WHERE status = 'pending';
```

### Leaving a band without losing the last admin
Every join, leave, promote and demote takes the same lock first. Without it, two admins leaving at once can leave a band with none (write skew).
```sql
BEGIN;
SELECT 1 FROM bands WHERE profile_id = :band_id FOR UPDATE;

UPDATE band_members SET left_at = clock_timestamp(), is_admin = false
WHERE band_id = :band_id AND musician_id = :me AND left_at IS NULL;

UPDATE band_members SET is_admin = true
WHERE id = (SELECT id FROM band_members
            WHERE band_id = :band_id AND left_at IS NULL
            ORDER BY joined_at, id LIMIT 1)
  AND NOT EXISTS (SELECT 1 FROM band_members
                  WHERE band_id = :band_id AND left_at IS NULL AND is_admin);
-- if no active members remain, set the band's profile status to inactive
-- insert MemberLeft (and BandAdminChanged) into outbox_events
COMMIT;
```

### Answering a request exactly once
```sql
UPDATE membership_requests
SET status = 'accepted', responded_by = :me, responded_at = now()
WHERE id = :id AND status = 'pending' AND expires_at > now();
-- 0 rows: someone answered first, or it expired. Return 409.
```
Take the band lock first, and add the member in the same transaction. Expired rows still marked pending must be closed before a new request is created, or the unique index blocks it.

## Social
The final design is `services/social/src/social_service/migrations/versions/v0001_tables.sql`, which replaces this listing.
```sql
posts       (id PK, author_profile_id, caption, created_at, deleted_at)
post_images (post_id FK, image_key, position)
follows     (follower_profile_id, target_type, target_id,
             PRIMARY KEY (follower_profile_id, target_type, target_id))  -- profile / concert
likes       (profile_id, target_type, target_id,
             PRIMARY KEY (profile_id, target_type, target_id))
like_counts (target_type, target_id, count, PRIMARY KEY (target_type, target_id))
follower_counts (target_type, target_id, count, PRIMARY KEY (target_type, target_id))
comments    (id PK, target_type, target_id, author_profile_id, body, created_at, deleted_at)
```
Fan-out needs an index on `follows (target_type, target_id)`.

## Concert and Opportunity
The final designs are Concert's first migration (`services/concert/src/concert_service/migrations/versions/v0001_tables.sql`) and Opportunity's (`services/opportunity/src/opportunity_service/migrations/versions/v0001_tables.sql`), which replace this listing.
```sql
concerts            (id PK, venue_id, title, starts_at, status)
concert_performers  (concert_id, band_id, slot_order, added_at, removed_at,
                     PRIMARY KEY (concert_id, band_id))
opportunities       (id PK, author_id, type, jampad_id NULL, title, status, closes_at)
applications        (id PK, opportunity_id, applicant_id, status, UNIQUE (opportunity_id, applicant_id))
application_attachments (id PK, application_id, kind, url_or_key)
```
Application states: applied, shortlisted, selected, rejected, withdrawn. Being selected creates a band invite through an event; it does not add the member.

## Feed
The final design is Feed's first migration (`services/feed/src/feed_service/migrations/versions/v0001_tables.sql`), which replaces this listing.
```sql
feed_items          (id PK, source_event_id UNIQUE, type, actor_profile_id, subject_type,
                     subject_id, city, country, payload JSONB, status, occurred_at, expires_at)
feed_item_audiences (feed_item_id, target_type, target_id)
feed_entries        (owner_profile_id, feed_item_id, occurred_at,
                     PRIMARY KEY (owner_profile_id, feed_item_id))  -- partition by owner_profile_id
```
The primary key keeps an item to one entry per feed, even when several followed bands play the same concert.

## Chat
The final design is `services/chat/src/chat_service/migrations/versions/v0001_tables.sql`, which replaces this listing.
```sql
conversations (id PK, profile_low, profile_high, status, requested_by, last_message_at,
               UNIQUE (profile_low, profile_high), CHECK (profile_low < profile_high))
messages      (id, conversation_id, sender_profile_id, sender_user_id, client_message_id,
               body, created_at, PRIMARY KEY (conversation_id, id),
               UNIQUE (conversation_id, sender_user_id, client_message_id))
               -- partition by conversation_id
read_states   (conversation_id, user_id, last_read_message_id, PRIMARY KEY (conversation_id, user_id))
```
Check band inbox access against current admins, never a copied list.

## News
The final design is `contracts/tables/news.sql`, which replaces this listing.
```sql
news_sources      (id PK, name, feed_url, is_enabled)
news_stories      (id PK, headline, category, artist_names TEXT[], country, published_at, expires_at)
news_articles     (id PK, story_id FK, source_id FK, url UNIQUE, title, published_at)
news_story_genres (story_id, genre_id)
```

## Every publishing service
```sql
outbox_events (id PK, topic, key, type, payload, created_at, published_at NULL)
```
The relay reads unpublished rows in order. A crash after publishing sends the event again, so consumers must ignore repeats.

## Notification
The final design is `services/notification/src/notification_service/migrations/versions/v0001_tables.sql`.
