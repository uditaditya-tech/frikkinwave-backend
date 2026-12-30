# 0009. Selecting someone at an audition becomes an invite through an event

Date: 2026-12-30. Status: accepted.

```text
Opportunity                    Kafka                  Profile
select applicant  --> ApplicationSelected --> create a pending invite
                                                 |
                                       the musician accepts or declines
```

**Decision:** Opportunity only records that an applicant was selected and announces it. Profile reads the event and creates the invite. The musician joins only by accepting it.

**Why:** Opportunity never touches band membership, so the admin and consent rules live in one place. If Profile is down, the selection is still saved and the invite follows later.

**Repeats:** the invite stores the application's ID under a unique rule, so a repeated event cannot invite twice.

**When Profile already knows better:**
- The musician has asked to join the same band: that request is accepted, because now both sides agree.
- An invite is already pending, they are already a member, or one side has blocked the other: nothing happens.

**Cost:** the invite appears a moment after the selection, and the admin is not told if it was skipped.

**Rejected:** a gRPC call that creates the invite during the selection. Two services would have to succeed together, and a timeout would leave it unclear whether the invite exists.
