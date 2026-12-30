# 0027. Opening a feed

Date: 2026-12-30. Status: accepted.

```text
who is asking? --> find up to a few hundred items --> rank --> keep the order in Redis
                                                                       |
                                        next page: only this --> load what 20 items show
```

**What is found:** copies in the reader's feed, items of popular authors they follow, their own activity, nearby items, and news.

**Order:** newest first. Items from the reader's country count as 12 hours newer (`COUNTRY_BOOST_HOURS`), and so does news about a genre on their profile. That is easy to explain and to change, and there is no data yet to learn a better order from.

**Nearby:** the same city. If that gives fewer than 20 items, the rest of the country helps out.

**Two limits protect what people follow:** at most one item in eight is news, and at most one in three is nearby while followed items remain. Otherwise a busy city would fill the feed of somebody who follows a few quiet bands.

**Scrolling:** the cursor holds the time of the first page and a position. The order stays in Redis for 10 minutes. If Redis has lost it, it is worked out again as of that time. New items therefore wait for the next refresh. After ten minutes, or without Redis, a follow, block or deletion made while scrolling can shift the order by a few places.

**Checked again on every page:** deleted, hidden and blocked things are left out even if they were ranked a minute ago. The page is then filled up from further down.

**When something is down:**

| Down | What happens |
| --- | --- |
| Redis | Everything works, only slower. It is left alone for a second after each failure. |
| Social | The last known follows and posts are used. Without them, only the copies are shown. |
| Profile | The last known names are used, for an hour. Without them, those items are missing. |
| Profile, and no permission check in the last minute | 503. A feed is never shown to somebody unchecked. |

If anything is missing or out of date, `partial` is true, so the app can say so.

**Costs:** a removed band admin can open the band's feed for one more minute. While Profile is down, a hidden profile can stay visible for up to an hour.
