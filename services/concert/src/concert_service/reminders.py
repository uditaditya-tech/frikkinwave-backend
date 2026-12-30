"""reminder-job, every few minutes: "tomorrow you play", or "tomorrow is that concert".

Exactly one per concert and start time. The mark and the event are saved together, so
stopping halfway loses nothing. Two runs at once take different rows (SKIP LOCKED).
Moving a concert changes starts_at, so its reminder becomes due again.
"""

from frikkinwave.events.v1.concert_pb2 import ConcertEvent, ConcertReminderDue
from frikkinwave_service.database import Connection, fetch_all

from concert_service.concerts import publish, snapshot


async def remind(conn: Connection, limit: int = 100) -> int:
    """Handles some, and says how many. 0 means that none are left."""
    rows = await fetch_all(
        conn,
        """UPDATE concerts SET reminded_for = starts_at, version = version + 1
           WHERE id IN (SELECT id FROM concerts c
                        WHERE status = 'scheduled'
                          AND starts_at > now() AND starts_at <= now() + interval '24 hours'
                          AND reminded_for IS DISTINCT FROM starts_at
                          -- Hidden, perhaps only for a while. Then it is still due.
                          AND NOT EXISTS (SELECT 1 FROM unavailable_profiles
                                          WHERE profile_id = c.venue_id)
                        ORDER BY starts_at LIMIT %(limit)s FOR UPDATE SKIP LOCKED)
           RETURNING id, venue_id, title, description, starts_at, time_zone, status, version""",
        limit=limit,
    )
    for row in rows:
        fact = ConcertReminderDue(concert=await snapshot(conn, row))
        await publish(conn, row, ConcertEvent(concert_reminder_due=fact))
    return len(rows)
