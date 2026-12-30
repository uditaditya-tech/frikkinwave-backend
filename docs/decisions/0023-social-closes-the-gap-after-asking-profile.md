# 0023. Social closes the gap after asking Profile

Date: 2026-12-30. Status: accepted.

**Problem:** Social asks Profile "may they, and is anyone blocked?", and then saves. A block, a ban or an erasure can happen in between. A follow would survive a block, and a comment would survive its author's erasure.

```text
Social asks Profile: allowed
                               the star blocks the fan
                               Social hears of it, finds no follow to remove
Social saves the follow        <- would stay forever
```

**Decision:** Social keeps a small copy of blocks and of unavailable profiles, built from `profile.events`. Every write first takes a shared lock on the profiles involved, and then looks at the copy. Reacting to a block or an erasure takes the same lock alone. So one of the two always sees the other.

**Why shared locks:** thousands of people can follow one star at the same time without waiting for each other. Only a block or an erasure waits.

**Profile is still asked every time.** The copy is a moment behind, so on its own it would miss a fresh block.

**Existence of concerts and news** works in a similar way: Social keeps a list of valid IDs from `concert.events` and `news.events`. Asking those services on every like would make likes fail whenever they are down.

**Costs:**
- After an unblock, following can be refused for a second or two.
- A new concert cannot be liked until its event arrives, usually within a second.

**Rejected:** holding a database transaction open while asking Profile. A slow Profile would use up all of Social's connections.
