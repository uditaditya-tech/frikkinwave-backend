# 0026. What becomes a feed item, and for whom

Date: 2026-12-30. Status: accepted.

**Problem:** the feed is built from the events of five services. The plan did not say who sees each item, or what happens to it when the thing itself changes.

**Decision:**

| Event | Item | Copied to followers of | Goes away when |
| --- | --- | --- | --- |
| new profile | `profile_created` | the profile | the profile is erased |
| member joined | `member_joined` | the band and the musician | the member leaves |
| video, post | `video`, `post` | the author | it is deleted |
| concert | `concert` | the concert, its venue, each band | it has started |
| reminder | `concert_reminder` | the same | it has started |
| audition, jam | `audition`, `jam` | the author | it is closed |
| news | `news` | nobody: it is found when a feed opens | it expires or is taken down |

- **A concert appears once.** The reminder replaces the earlier item. If the concert is moved after that, the item turns back into a normal one until the next reminder.
- **Not shared means never in the feed,** and that includes a concert's reminder. Followers of such a concert are reminded by Notification (step 8).
- **A cancelled concert stays visible** as cancelled, so that people find out.
- **Hiding a profile changes no item,** because it can be undone (decision 0024). Hidden profiles are left out when a feed is opened.
- **A post's text is not copied into Feed.** It is read from Social when shown, so a deleted post never appears from a copy.

**Following and unfollowing:** a new follower gets the 20 newest copied items. Unfollowing takes out everything that came only through that follow.

**No gap between the two:** followers are listed only after an item is saved. So somebody who follows at that moment is either on the list, or finds the item among the 20 newest.

**When Profile or Social is down,** `feed-fanout` waits and tries again. It never guesses that nobody follows an author, because the item would be lost for good.

**Cost:** Kafka keeps events for seven days. A Feed database that has to be rebuilt from Kafka gets back only that week.
