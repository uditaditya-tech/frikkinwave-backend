"""Our copies of who runs each profile, what it is called, and who follows a concert."""

from collections.abc import Collection
from uuid import UUID

from frikkinwave.common.v1.types_pb2 import ProfileStatus
from frikkinwave.events.v1.profile_pb2 import ProfileEvent, ProfileSnapshot
from frikkinwave_service.database import Connection, fetch_all


class NotYetKnown(Exception):
    """An event names a profile whose own event has not arrived. The two came through
    different topics, so trying again in a moment helps.
    """


async def who_runs(conn: Connection, profiles: Collection[UUID]) -> dict[UUID, UUID]:
    """Users, each with one of these profiles that they run."""
    wanted = set(profiles)
    known = await fetch_all(
        conn,
        "SELECT profile_id FROM known_profiles WHERE profile_id = ANY(%(ids)s)",
        ids=list(wanted),
    )
    if len(known) < len(wanted):
        raise NotYetKnown
    rows = await fetch_all(
        conn,
        """SELECT user_id, profile_id FROM profile_controllers
           WHERE profile_id = ANY(%(ids)s) ORDER BY user_id, profile_id DESC""",
        ids=list(wanted),
    )
    return {row["user_id"]: row["profile_id"] for row in rows}


async def followers(conn: Connection, concert: UUID) -> dict[UUID, UUID]:
    rows = await fetch_all(
        conn,
        """SELECT c.user_id, c.profile_id FROM concert_followers f
           JOIN profile_controllers c ON c.profile_id = f.profile_id
           WHERE f.concert_id = %(concert)s ORDER BY c.user_id, c.profile_id DESC""",
        concert=concert,
    )
    return {row["user_id"]: row["profile_id"] for row in rows}


async def learn(conn: Connection, event: ProfileEvent) -> None:
    """Before anyone is told about the same event."""
    version = event.metadata.aggregate_version
    match event.WhichOneof("payload"):
        case "profile_created":
            await _save(conn, event.profile_created.profile, version)
        case "profile_updated":
            await _save(conn, event.profile_updated.profile, version)
        case "profile_status_changed":
            changed = event.profile_status_changed
            await _set_status(conn, UUID(changed.profile_id), changed.status, version)
        case "member_joined":
            joined = event.member_joined
            if joined.is_admin:
                await _add_controller(conn, joined.band_id, joined.musician_user_id)
        case "member_left":
            left = event.member_left
            await _remove_controller(conn, left.band_id, left.musician_user_id)
        case "band_admin_changed":
            admin = event.band_admin_changed
            change = _add_controller if admin.is_admin else _remove_controller
            await change(conn, admin.band_id, admin.musician_user_id)


def _name(status: "ProfileStatus.ValueType") -> str:
    return ProfileStatus.Name(status).removeprefix("PROFILE_STATUS_").lower()


async def _save(conn: Connection, profile: ProfileSnapshot, version: int) -> None:
    await conn.execute(
        """INSERT INTO known_profiles AS k (profile_id, display_name, status, version)
           VALUES (%s, %s, %s, %s)
           ON CONFLICT (profile_id) DO UPDATE
           SET display_name = excluded.display_name, status = excluded.status,
               version = excluded.version
           WHERE k.version < excluded.version AND k.status <> 'deleted'""",
        (UUID(profile.id), profile.display_name, _name(profile.status), version),
    )
    if profile.owner_user_id:
        await _add_controller(conn, profile.id, profile.owner_user_id)


async def _set_status(
    conn: Connection, profile: UUID, status: "ProfileStatus.ValueType", version: int
) -> None:
    if status != ProfileStatus.PROFILE_STATUS_DELETED:
        await conn.execute(
            """UPDATE known_profiles SET status = %s, version = %s
               WHERE profile_id = %s AND version < %s AND status <> 'deleted'""",
            (_name(status), version, profile, version),
        )
        return
    await conn.execute(
        """INSERT INTO known_profiles (profile_id, display_name, status, version)
           VALUES (%s, '', 'deleted', %s)
           ON CONFLICT (profile_id) DO UPDATE
           SET display_name = '', status = 'deleted', version = excluded.version""",
        (profile, version),
    )
    await conn.execute("DELETE FROM profile_controllers WHERE profile_id = %s", (profile,))
    await conn.execute("DELETE FROM concert_followers WHERE profile_id = %s", (profile,))


async def _add_controller(conn: Connection, profile: str, user: str) -> None:
    await conn.execute(
        "INSERT INTO profile_controllers (profile_id, user_id) VALUES (%s, %s)"
        " ON CONFLICT DO NOTHING",
        (UUID(profile), UUID(user)),
    )


async def _remove_controller(conn: Connection, profile: str, user: str) -> None:
    await conn.execute(
        "DELETE FROM profile_controllers WHERE profile_id = %s AND user_id = %s",
        (UUID(profile), UUID(user)),
    )


async def erase_user(conn: Connection, user: UUID) -> None:
    # This row first: it is the lock that everyone adding an alert holds.
    await conn.execute("DELETE FROM recipients WHERE user_id = %s", (user,))
    await conn.execute("DELETE FROM notifications WHERE user_id = %s", (user,))
    await conn.execute("DELETE FROM profile_controllers WHERE user_id = %s", (user,))
