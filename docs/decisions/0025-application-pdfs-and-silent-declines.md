# 0025. Application PDFs, and declines that stay silent

Date: 2026-12-30. Status: accepted.

## PDFs

**Problem:** PDFs are private and cost storage. Somebody has to decide how long they stay and who can open them.

**Decision:**

| The PDF | What happens |
| --- | --- |
| belongs to an application | stays until the applicant's account is erased |
| its application is withdrawn or cancelled | deleted at once, unless another application uses it |
| no application used it within a day | deleted the next time its owner uploads a PDF |

- **Limit:** a musician can start 20 uploads a day.
- **Who can open one:** the applicant, and whoever may act as the author. Everybody else gets "not found". The link works for five minutes, and the browser always saves the file instead of opening it.
- **Never logged or announced:** file names, messages and links. Only `media-worker` is told the file's key.

**Why no job:** unused files are cleaned up during the next upload, so nothing has to run on a timer.

**Costs:** the last unused PDF of somebody who never uploads again stays until their account is erased. And a PDF that was deleted with its application no longer counts towards the limit.

## Silent declines

**Problem:** the contract says that a musician is not told when their jam request is declined. Hiding the word "declined" is not enough, because other answers could give it away.

**Decision:** a declined jam application or invite behaves exactly like an unanswered one for the person who sent it:

- It shows the same status, and can still be withdrawn.
- Inviting again says that an invite is already open, until the first one would have expired.
- A block or a deletion cancels it along with the unanswered ones.

**One hint remains:** the person who declined can send an invite of their own, which would not be possible if the first one were really open.

Audition answers are told, because bands are expected to reply.
