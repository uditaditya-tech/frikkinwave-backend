# 0024. Hiding a profile changes nothing that cannot be undone

Date: 2026-12-30. Status: accepted.

**Problem:** the first design cancelled a venue's concerts as soon as the venue was hidden, and took a hidden band off its line-ups. But hiding is often temporary. A moderator can undo it, a ban can be lifted, and somebody deleting their account has 30 days to change their mind. One mistaken decision would have cancelled a whole season.

**Decision:** only final states change data.

| The profile is | A venue's concerts | A band on line-ups |
| --- | --- | --- |
| hidden | not shown, reminders wait | left out when shown, keeps its place |
| inactive (a band without members) | – | removed from future concerts |
| deleted | future ones are cancelled | removed from future concerts |

**How:** Concert keeps a small list of unavailable profiles, built from `profile.events`. Every write takes a shared lock on the profiles involved and then looks at the list. Reacting to a change takes the same lock alone (as in decision 0023).

**When a venue edits a line-up with a hidden band,** the band was not shown to it. So leaving that band out of the new line-up does not remove it.

**Past concerts stay** when a venue is deleted, because they are also the bands' history. The venue's description is erased.

**No copy of blocks here.** A block never changes a line-up that is already announced: the band can withdraw. So a block that arrives a moment too late does no harm.

**Reminders:** a concert announced less than 24 hours before gets none, because the announcement already is one. Moving it makes a reminder due again.

**Cost:** fans are not told while a venue is hidden. Its concert just disappears until a decision is final.
