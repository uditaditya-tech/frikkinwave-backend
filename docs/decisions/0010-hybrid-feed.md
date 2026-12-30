# 0010. A hybrid feed controlled by one follower limit

Date: 2026-12-30. Status: accepted.

```text
Event --> feed item --> followers <= limit?
                          |yes                      |no
                    write an entry into       write nothing more;
                    every follower's feed     found when the feed opens
```

**Decision:** when an item is created, Feed asks Social how many followers each audience has. Up to the limit, the item is copied into every follower's feed (fan-out). Above it, the item is looked up when a follower opens the feed (merge). Each item remembers which one was chosen.

**Why:** copying makes reads fast but means a million writes for one celebrity post. Looking up makes writes cheap but reads slow. Most authors are small and most reads are of small authors, so each gets the cheaper side.

**Experiments:** a limit of 0 gives pure fan-in, and an unlimited one gives pure fan-out. The choice is stored per item, so changing the limit affects only new items and never loses or repeats old ones.

**Large audiences:** one job reads one page of followers, publishes it as batches of 1,000, then publishes a job for the next page. No job runs for long, and a crash repeats one page. Repeats are harmless because an entry can exist only once.

**Outbox:** the first job is saved with the feed item in one transaction. Without that, a crash between the two would lose the fan-out, because the repeated event would find the item already there. Later jobs go straight to Kafka, since no database change goes with them.

**Order while scrolling:** the ranked list of up to 500 IDs is kept in Redis for 10 minutes, so pages stay consistent while new items arrive. If Redis loses it, the feed is ranked again.

**Costs:** two ways of reading to maintain, and an item can reach some followers seconds after others.

**Rejected:** pure fan-out (celebrity delay) and pure fan-in (every feed opening queries everything followed).
