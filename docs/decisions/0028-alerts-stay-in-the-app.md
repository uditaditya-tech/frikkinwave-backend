# 0028. Alerts stay in the app

Date: 2026-12-30. Status: accepted. Replaces the sending parts of decision 0012.

**Decision:** nothing is sent outside the app: no email, SMS, WhatsApp or browser alerts for a closed site. Alerts are saved as a list and announced live while the site is open. Udit decided this on 2026-12-30.

**What goes:** `notify-sender`, the `notify.*` topics, four tables, preferences, phone confirmation and unsubscribe links. Notification stores no email address or phone number. The job messages in `notify.proto` stay unused, because published messages are never removed.

**Cost:** somebody who does not open the site learns of a concert reminder only when they come back.

```text
event --> notify-worker --> Postgres (the truth) --> Redis (a hint) --> live --> browser
                                 ^                                                 |
                                 +------------- fetches what is new ---------------+
```

**A hint may get lost,** when Redis is down or a pod stops at the wrong moment. So `live` compares everyone's newest number with Postgres every 20 seconds, with one query for the whole pod, and at once when Redis is back. Browsers that reconnect together share a query too.

**Two consumers in `notify-worker`:** profile events, and everything else. An event can name a profile whose own event has not arrived yet. It is then tried again for about 30 seconds, and a consumer reads nothing else in the meantime. In a single consumer, the missing event could never arrive.

**One event, several alerts:** everyone involved is locked first, in one order. Locking alert by alert would let two events wait for each other.

**Fewer repeats:**
- Someone who follows a concert and also plays there hears about it once, as the band.
- A removed admin gets one alert, not two.
- Several comments on a post are one alert until it is read, like messages.
- A concert that has already started causes no alerts.

**Limits:** 20 open tabs per person on each pod. Alerts are deleted after 90 days.

**Added to `ConcertUpdated`:** `previous_title`. Without it, a renamed concert looked like one with a new description.
