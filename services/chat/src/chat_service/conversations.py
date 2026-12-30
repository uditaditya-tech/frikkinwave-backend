"""The inbox, first messages waiting for an answer, and answering them."""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from frikkinwave.common.v1.types_pb2 import ProfileStatus
from frikkinwave.events.v1.chat_pb2 import ChatEvent, ConversationAccepted
from frikkinwave.profile.v1.profile_service_pb2 import ProfileSummary
from frikkinwave_service import paging
from frikkinwave_service.database import Connection, fetch_all
from frikkinwave_service.http import Problem
from frikkinwave_service.links import public_url
from frikkinwave_service.live import Publisher

from chat_service import messages
from chat_service.access import Access, type_name
from chat_service.sockets import channel


async def list_box(
    conn: Connection, user: UUID, acting: UUID, box: str, cursor: str | None, limit: int
) -> tuple[list[dict[str, Any]], str | None]:
    """The inbox: accepted ones, and those where we wrote first and wait. Ones that this
    side declined are in neither box.
    """
    time, last = paging.after(cursor)
    rows = await fetch_all(
        conn,
        """WITH mine AS (
               (SELECT id, profile_high AS other, status, requested_by, last_seq, last_message_at
                FROM conversations
                WHERE profile_low = %(me)s AND last_seq > 0
                  AND CASE WHEN %(requests)s
                      THEN status = 'requested' AND requested_by <> %(me)s
                      ELSE status = 'accepted' OR requested_by = %(me)s END
                  AND (%(time)s::timestamptz IS NULL
                       OR (last_message_at, id) < (%(time)s, %(last)s::uuid))
                ORDER BY last_message_at DESC, id DESC LIMIT %(limit)s)
               UNION ALL
               (SELECT id, profile_low, status, requested_by, last_seq, last_message_at
                FROM conversations
                WHERE profile_high = %(me)s AND last_seq > 0
                  AND CASE WHEN %(requests)s
                      THEN status = 'requested' AND requested_by <> %(me)s
                      ELSE status = 'accepted' OR requested_by = %(me)s END
                  AND (%(time)s::timestamptz IS NULL
                       OR (last_message_at, id) < (%(time)s, %(last)s::uuid))
                ORDER BY last_message_at DESC, id DESC LIMIT %(limit)s))
           SELECT id, other, status, requested_by, last_seq, last_message_at FROM mine
           ORDER BY last_message_at DESC, id DESC LIMIT %(limit)s""",
        me=acting,
        requests=box == "requests",
        time=time,
        last=last,
        limit=limit + 1,
    )
    rows, following = paging.page(rows, limit, time="last_message_at", row_id="id")
    await _add_details(conn, user, rows)
    return rows, following


async def _add_details(conn: Connection, user: UUID, rows: Sequence[dict[str, Any]]) -> None:
    """The last message, and how many this person has not read."""
    found = {
        row["conversation_id"]: row
        for row in await fetch_all(
            conn,
            """SELECT m.conversation_id, m.seq, m.sender_profile_id, m.sender_user_id, m.body,
                      m.deleted_at, m.created_at, coalesce(r.last_read_seq, 0) AS last_read_seq
               FROM unnest(%(ids)s::uuid[], %(seqs)s::bigint[]) AS w (id, seq)
               JOIN messages m ON m.conversation_id = w.id AND m.seq = w.seq
               LEFT JOIN read_states r ON r.conversation_id = w.id AND r.user_id = %(user)s""",
            ids=[row["id"] for row in rows],
            seqs=[row["last_seq"] for row in rows],
            user=user,
        )
    }
    for row in rows:
        row["last_message"] = found[row["id"]]


async def answer(
    conn: Connection, user: UUID, acting: UUID, talk: UUID, *, accept: bool
) -> dict[str, Any]:
    row = await messages.find(conn, talk, acting, lock=True)
    if row["status"] != "requested" or row["requested_by"] == acting:
        raise Problem(409, "not_requested", "There is nothing to answer")
    row["status"] = "accepted" if accept else "declined"
    await conn.execute("UPDATE conversations SET status = %s WHERE id = %s", (row["status"], talk))
    if accept:  # a decline stays silent
        fact = ConversationAccepted(
            conversation_id=str(talk),
            requester_profile_id=str(row["other"]),
            accepter_profile_id=str(acting),
        )
        await messages.announce(
            conn,
            "chat.events",
            ChatEvent(conversation_accepted=fact),
            aggregate_id=str(talk),
            actor_user_id=str(user),
        )
    await _add_details(conn, user, [row])
    return row


async def show(
    access: Access, live: Publisher, user: UUID, acting: UUID, rows: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    others = {row["other"] for row in rows}
    profiles = await access.summaries(others)
    # Whether somebody is online is told only to those they agreed to talk to.
    people = await access.people({row["other"] for row in rows if row["status"] == "accepted"})
    online = await live.who_listens({channel(one) for users in people.values() for one in users})
    return [
        {
            "id": str(row["id"]),
            "other_profile": _summary(profiles.get(row["other"])),
            "status": "requested"
            if row["status"] == "declined" and row["requested_by"] == acting
            else row["status"],
            "last_message": messages.show(row["last_message"], user, acting),
            "unread_count": max(row["last_seq"] - row["last_message"]["last_read_seq"], 0),
            "other_is_online": any(channel(one) in online for one in people.get(row["other"], ())),
        }
        for row in rows
    ]


def _summary(profile: ProfileSummary | None) -> dict[str, Any] | None:
    if profile is None:
        return None
    return {
        "id": profile.id,
        "type": type_name(profile),
        "status": ProfileStatus.Name(profile.status).removeprefix("PROFILE_STATUS_").lower(),
        "handle": profile.handle,
        "display_name": profile.display_name,
        "avatar_url": public_url(profile.avatar_key, 256) if profile.avatar_key else None,
        "city": profile.location.city,
        "country": profile.location.country,
    }
