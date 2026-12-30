"""Sending, reading and deleting messages. The text goes nowhere except into this
database and to the two sides' own browsers.
"""

import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, LiteralString
from uuid import UUID

from frikkinwave.events.v1.chat_pb2 import ChatEvent, ConversationRead, MessageSent
from frikkinwave_service.database import Connection, fetch_all, fetch_one
from frikkinwave_service.http import Problem
from frikkinwave_service.locks import lock_shared
from frikkinwave_service.outbox import announcer

from chat_service.access import People, forbidden, not_found

announce = announcer("chat")
A_MINUTE = 30
NEW_PEOPLE_A_DAY = 20
ASK_AGAIN = timedelta(days=30)
CLEAN: LiteralString = """DELETE FROM sending WHERE user_id IN (
                              SELECT user_id FROM sending
                              WHERE minute_at < now() - interval '1 day'
                                AND day_at < now() - interval '1 day' LIMIT 5000)"""


def awaiting_reply() -> Problem:
    """Also after a decline, which is not revealed."""
    return Problem(409, "awaiting_reply", "Wait until they answer")


def too_many(seconds: int) -> Problem:
    headers = {"Retry-After": str(max(seconds, 1))}
    return Problem(429, "rate_limited", "Too many messages", headers=headers)


@dataclass(frozen=True, slots=True)
class Sent:
    row: dict[str, Any]
    is_new: bool  # false for a retry, which nobody has to hear about again


async def send(
    conn: Connection,
    user: UUID,
    acting: UUID,
    to: UUID,
    client_message_id: UUID,
    body: str,
    people: People,
) -> Sent:
    """Expects Access.write to have allowed it."""
    await _both_exist(conn, acting, to)
    talk = await _open(conn, acting, to)
    earlier = await fetch_one(
        conn,
        """SELECT conversation_id, seq, sender_profile_id, sender_user_id, body, deleted_at,
                  created_at
           FROM messages WHERE conversation_id = %(talk)s AND sender_user_id = %(user)s
             AND client_message_id = %(client)s""",
        talk=talk["id"],
        user=user,
        client=client_message_id,
    )
    if earlier:
        return Sent(earlier, is_new=False)

    is_request = False
    if talk["status"] != "accepted" and talk["requested_by"] == acting:
        if talk["status"] == "declined" or (talk["last_seq"] and not talk["may_ask_again"]):
            raise awaiting_reply()
        is_request = True
    await _count(conn, user, is_request=is_request)

    seq = talk["last_seq"] + 1
    row = await fetch_one(
        conn,
        """INSERT INTO messages (conversation_id, seq, sender_profile_id, sender_user_id,
                                 client_message_id, body)
           VALUES (%(talk)s, %(seq)s, %(acting)s, %(user)s, %(client)s, %(body)s)
           RETURNING conversation_id, seq, sender_profile_id, sender_user_id, body, deleted_at,
                     created_at""",
        talk=talk["id"],
        seq=seq,
        acting=acting,
        user=user,
        client=client_message_id,
        body=body,
    )
    assert row is not None  # noqa: S101
    # Whoever replies has accepted. That is not announced: the message says it.
    await conn.execute(
        """UPDATE conversations
           SET last_seq = %s, last_message_at = %s, status = %s,
               requested_at = CASE WHEN %s THEN now() ELSE requested_at END
           WHERE id = %s""",
        (
            seq,
            row["created_at"],
            "requested" if is_request else "accepted",
            is_request,
            talk["id"],
        ),
    )
    fact = MessageSent(
        conversation_id=str(talk["id"]),
        seq=seq,
        sender_profile_id=str(acting),
        recipient_profile_id=str(to),
        recipient_user_ids=[str(one) for one in people[to]],
        is_request=is_request,
    )
    await _announce(conn, talk["id"], ChatEvent(message_sent=fact), user)
    # Whoever answers has read what is above. Announced only if something was unread.
    had_unread = await _unread(conn, talk["id"], user, acting, before=seq)
    await _remember_place(conn, talk["id"], user, seq)
    if had_unread:
        await _announce_read(conn, talk["id"], user)
    return Sent(row, is_new=True)


async def _both_exist(conn: Connection, acting: UUID, to: UUID) -> None:
    """The reaction to a deleted profile takes the same locks. So it either sees this
    message, or this sees that the profile is gone.
    """
    await lock_shared(conn, acting, to)
    rows = await fetch_all(
        conn,
        "SELECT profile_id FROM deleted_profiles WHERE profile_id = ANY(%(ids)s)",
        ids=[acting, to],
    )
    gone = {row["profile_id"] for row in rows}
    if acting in gone:
        raise forbidden()
    if gone:
        raise not_found()


async def _open(conn: Connection, acting: UUID, to: UUID) -> dict[str, Any]:
    """The conversation of these two, locked. That numbers its messages, and settles
    two people writing to each other for the first time at once.
    """
    low, high = sorted((acting, to))
    await conn.execute(
        """INSERT INTO conversations (id, profile_low, profile_high, requested_by)
           VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING""",
        (uuid.uuid4(), low, high, acting),
    )
    row = await fetch_one(
        conn,
        """SELECT id, status, requested_by, last_seq,
                  requested_at < now() - %(wait)s::interval AS may_ask_again
           FROM conversations WHERE profile_low = %(low)s AND profile_high = %(high)s
           FOR UPDATE""",
        low=low,
        high=high,
        wait=ASK_AGAIN,
    )
    assert row is not None  # noqa: S101 - conversations are never deleted
    return row


async def _count(conn: Connection, user: UUID, *, is_request: bool) -> None:
    """One row per person, so two pods cannot each allow the last one."""
    row = await fetch_one(
        conn,
        """INSERT INTO sending AS s (user_id, minute_at, messages, day_at, requests)
           VALUES (%(user)s, now(), 1, now(), %(new)s)
           ON CONFLICT (user_id) DO UPDATE SET
               minute_at = CASE WHEN s.minute_at <= now() - interval '1 minute'
                                THEN now() ELSE s.minute_at END,
               messages = CASE WHEN s.minute_at <= now() - interval '1 minute'
                               THEN 1 ELSE s.messages + 1 END,
               day_at = CASE WHEN s.day_at <= now() - interval '1 day'
                             THEN now() ELSE s.day_at END,
               requests = CASE WHEN s.day_at <= now() - interval '1 day'
                               THEN %(new)s ELSE s.requests + %(new)s END
           RETURNING messages, requests,
               ceil(extract(epoch FROM minute_at + interval '1 minute' - now()))::int AS minute,
               ceil(extract(epoch FROM day_at + interval '1 day' - now()))::int AS day""",
        user=user,
        new=int(is_request),
    )
    assert row is not None  # noqa: S101
    # Raising undoes the count as well.
    if row["messages"] > A_MINUTE:
        raise too_many(row["minute"])
    if is_request and row["requests"] > NEW_PEOPLE_A_DAY:
        raise too_many(row["day"])


async def _announce(conn: Connection, talk: UUID, event: ChatEvent, user: UUID) -> None:
    await announce(conn, "chat.events", event, aggregate_id=str(talk), actor_user_id=str(user))


async def _announce_read(conn: Connection, talk: UUID, user: UUID) -> None:
    fact = ConversationRead(conversation_id=str(talk), user_id=str(user))
    await _announce(conn, talk, ChatEvent(conversation_read=fact), user)


async def _unread(conn: Connection, talk: UUID, user: UUID, acting: UUID, *, before: int) -> bool:
    row = await fetch_one(
        conn,
        """SELECT 1 FROM messages
           WHERE conversation_id = %(talk)s AND seq < %(before)s AND sender_profile_id <> %(me)s
             AND seq > coalesce((SELECT last_read_seq FROM read_states
                                 WHERE conversation_id = %(talk)s AND user_id = %(user)s), 0)
           LIMIT 1""",
        talk=talk,
        user=user,
        me=acting,
        before=before,
    )
    return row is not None


async def _remember_place(conn: Connection, talk: UUID, user: UUID, seq: int) -> bool:
    """False if this person has already read that far."""
    moved = await conn.execute(
        """INSERT INTO read_states AS r (conversation_id, user_id, last_read_seq)
           VALUES (%s, %s, %s)
           ON CONFLICT (conversation_id, user_id) DO UPDATE
           SET last_read_seq = excluded.last_read_seq
           WHERE r.last_read_seq < excluded.last_read_seq""",
        (talk, user, seq),
    )
    return moved.rowcount > 0


async def find(conn: Connection, talk: UUID, acting: UUID, *, lock: bool = False) -> dict[str, Any]:
    """404 to anyone outside. other is the other side."""
    query: LiteralString = """SELECT id, status, requested_by, last_seq, last_message_at,
                      CASE WHEN profile_low = %(me)s THEN profile_high ELSE profile_low END AS other
               FROM conversations
               WHERE id = %(id)s AND %(me)s IN (profile_low, profile_high) AND last_seq > 0"""
    row = await fetch_one(conn, query + (" FOR UPDATE" if lock else ""), id=talk, me=acting)
    if row is None:
        raise not_found()
    return row


async def read(conn: Connection, user: UUID, acting: UUID, talk: UUID, seq: int) -> None:
    """The lock keeps the event in order with new messages. Notification clears its alert
    only when everything is read, or a message that has just arrived would go unnoticed.
    """
    row = await find(conn, talk, acting, lock=True)
    seq = min(seq, row["last_seq"])
    if await _remember_place(conn, talk, user, seq) and seq == row["last_seq"]:
        await _announce_read(conn, talk, user)


async def list_some(
    conn: Connection,
    user: UUID,
    acting: UUID,
    talk: UUID,
    *,
    before: int | None,
    after: int | None,
    limit: int,
) -> dict[str, Any]:
    await find(conn, talk, acting)
    columns: LiteralString = """SELECT conversation_id, seq, sender_profile_id, sender_user_id,
                                       body, deleted_at, created_at
                                FROM messages WHERE conversation_id = %(talk)s"""
    if after is not None:
        rows = await fetch_all(
            conn,
            columns + " AND seq > %(after)s ORDER BY seq LIMIT %(limit)s",
            talk=talk,
            after=after,
            limit=limit + 1,
        )
        shown = rows[:limit]
    else:
        rows = await fetch_all(
            conn,
            columns
            + """ AND (%(before)s::bigint IS NULL OR seq < %(before)s)
                  ORDER BY seq DESC LIMIT %(limit)s""",
            talk=talk,
            before=before,
            limit=limit + 1,
        )
        shown = rows[:limit][::-1]
    return {
        "items": [show(row, user, acting) for row in shown],
        "has_more": len(rows) > limit,
    }


async def delete(conn: Connection, acting: UUID, talk: UUID, seq: int) -> UUID | None:
    """Returns the other side, or nothing if it was deleted already."""
    other: UUID = (await find(conn, talk, acting))["other"]
    row = await fetch_one(
        conn,
        """SELECT sender_profile_id, deleted_at FROM messages
           WHERE conversation_id = %(talk)s AND seq = %(seq)s FOR UPDATE""",
        talk=talk,
        seq=seq,
    )
    if row is None:
        raise not_found()
    if row["sender_profile_id"] != acting:
        raise Problem(403, "forbidden", "Only the side that wrote it can delete it")
    if row["deleted_at"]:
        return None
    await conn.execute(
        """UPDATE messages SET body = '', deleted_at = now()
           WHERE conversation_id = %s AND seq = %s""",
        (talk, seq),
    )
    return other


def show(row: dict[str, Any], user: UUID, acting: UUID) -> dict[str, Any]:
    """As this user sees it, acting as this profile."""
    return {
        "conversation_id": str(row["conversation_id"]),
        "seq": row["seq"],
        "sender_profile_id": str(row["sender_profile_id"]),
        "sent_by_me": row["sender_user_id"] == user and row["sender_profile_id"] == acting,
        "body": row["body"],
        "deleted": row["deleted_at"] is not None,
        "created_at": row["created_at"].isoformat(),
    }
