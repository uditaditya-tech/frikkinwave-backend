# 0018. People report, a moderator decides

Date: 2026-12-30. Status: accepted.

```text
report --> case in Social --> moderator decides
                                |-- dismiss
                                |-- remove post or comment  (Social does it)
                                |-- hide profile --> moderation.events --> Profile
                                '-- ban user     --> moderation.events --> Auth
                                                      Auth --> UserBanned --> Profile
```

**Decision:** Social stores reports, because it owns most of what is reported. Decisions that belong to another service travel as events, and that service makes the change.

**Who is a moderator:** a short list of user IDs in Social's settings, checked on every request. This is the one exception to "permission comes from profiles". It is not a role: no table or token says who is a moderator, so nobody can be given the power by changing data.

**Nothing is automatic:** however many people report something, it stays up until a moderator decides. Otherwise a group could silence anyone by reporting together.

**What can be reported:** posts, comments and profiles. For a concert or audition, report the profile behind it. DMs cannot be reported, because a moderator would have to read private messages. Blocking covers them.

**Reporters stay anonymous,** even to moderators.

**Every decision is recorded,** and bans and hiding can be undone. Band memberships, concerts and auditions that ended meanwhile do not come back.

**Costs:**
- A banned user can keep access for up to 15 minutes, as with any ended session.
- Changing the moderator list needs a deploy.
- A banned person can return with another Google account.

**Rejected:** an eleventh service (too small to justify one), and a role column on users (against the main permission rule, and one wrong write would create an administrator).
