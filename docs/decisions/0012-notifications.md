# 0012. Who is notified, and how

Date: 2026-12-30. Status: accepted. Everything about sending outside the app is replaced by decision 0028: the defaults, the categories, "Sending twice", and the reason that an email needs an address.

**Decision:** Notification keeps small copies of names, who runs each profile, and who follows each concert, all from events. It writes one row per person, then sends outside messages as separate jobs.

**Why copies:** an email needs a name and an address, and a reminder needs a list of followers. Asking three services for each alert would make every one of them a reason for alerts to fail. A copy that is a moment old is harmless here, because it never decides what someone may do.

## Who is told

Nobody is told about something they did themselves.

| Event | Who is told | Category |
| --- | --- | --- |
| Band invite, or request to list a past member | The musician | requests |
| Join request | The band's admins | requests |
| Request accepted | The side that asked | requests |
| Removed, or admin rights changed | The musician | bands |
| Added to or taken off a line-up | The band's admins | concerts |
| Band withdrew | The venue's creator | concerts |
| Concert moved, renamed or cancelled | Its followers and bands | concerts |
| Concert tomorrow | Its followers, bands and venue | concerts |
| Application received | The author's side | opportunities |
| Audition application rejected | The musician | opportunities |
| Jam invite, or a jam accepted | The other musician | opportunities |
| Comment on a post | The post's author | comments |
| New messages, or a first message | Whoever runs that inbox | messages |

**Never told:** follows, likes, news, new posts, declined jams or messages, withdrawn or expired requests, and rejected join requests. Being selected at an audition shows up as the band invite that follows, not as a second alert.

**Defaults:** email and browser alerts are on, except email for comments and messages. SMS and WhatsApp are off, need a confirmed number, and exist only for requests and concerts.

**Messages** show one alert per conversation until it is read. A browser alert is sent only if the person has no open chat.

**Numbering:** each person's notifications are numbered while their row is locked, so a browser that reconnects with its last number misses nothing.

**Sending twice or not at all:** if a sender stops midway, nobody knows whether the message left. Email and browser alerts try again. SMS and WhatsApp do not, because each one costs money.

**Rejected:** gRPC calls to Profile, Social and Auth for each alert.
