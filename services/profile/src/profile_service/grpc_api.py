"""What other services ask, defined in frikkinwave/profile/v1/profile_service.proto."""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

import grpc
from frikkinwave.common.v1.types_pb2 import ProfileType
from frikkinwave.profile.v1.profile_service_pb2 import (
    BatchCheckBlocksRequest,
    BatchCheckBlocksResponse,
    BatchCheckPermissionsRequest,
    BatchCheckPermissionsResponse,
    BatchGetProfilesRequest,
    BatchGetProfilesResponse,
    BatchListControllersRequest,
    BatchListControllersResponse,
    BlockResult,
    PermissionResult,
    ProfileControllers,
    ProfileSummary,
)
from frikkinwave.profile.v1.profile_service_pb2_grpc import ProfileServiceServicer
from frikkinwave_service.database import Database, fetch_all

from profile_service import access
from profile_service.events import location, status_number, type_number

MOST = 200


async def _ids(context: Any, entries: int, *texts: str) -> list[UUID]:
    if not 1 <= entries <= MOST:
        await context.abort(grpc.StatusCode.INVALID_ARGUMENT, f"send 1 to {MOST} entries")
    try:
        return [UUID(text) for text in texts]
    except ValueError:
        await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "an ID is not a UUID")
        raise


class ProfileService(ProfileServiceServicer):
    def __init__(self, database: Database) -> None:
        self._database = database

    async def BatchGetProfiles(  # noqa: N802 - gRPC's name
        self, request: BatchGetProfilesRequest, context: Any
    ) -> BatchGetProfilesResponse:
        ids = await _ids(context, len(request.profile_ids), *request.profile_ids)
        async with self._database.replica() as conn:
            rows = await fetch_all(
                conn,
                """SELECT p.id, p.type, p.status, p.handle, p.display_name, p.avatar_key,
                          p.city, p.country, p.version,
                          coalesce(j.lat, v.lat) AS lat, coalesce(j.lng, v.lng) AS lng,
                          coalesce(j.is_address_public, true) AS is_exact,
                          ARRAY(SELECT genre_id::text FROM profile_genres
                                WHERE profile_id = p.id ORDER BY genre_id) AS genre_ids
                   FROM profiles p
                   LEFT JOIN jampads j ON j.profile_id = p.id
                   LEFT JOIN venues v ON v.profile_id = p.id
                   WHERE p.id = ANY(%(ids)s) AND p.status IN ('active', 'inactive')""",
                ids=ids,
            )
        return BatchGetProfilesResponse(
            profiles=[
                ProfileSummary(
                    id=str(row["id"]),
                    type=type_number(row["type"]),
                    status=status_number(row["status"]),
                    handle=row["handle"],
                    display_name=row["display_name"],
                    avatar_key=row["avatar_key"] or "",
                    location=location(row),
                    version=row["version"],
                    genre_ids=row["genre_ids"],
                )
                for row in rows
            ]
        )

    async def BatchCheckPermissions(  # noqa: N802
        self, request: BatchCheckPermissionsRequest, context: Any
    ) -> BatchCheckPermissionsResponse:
        checks = request.checks
        users = await _ids(context, len(checks), *(check.user_id for check in checks))
        profiles = await _ids(context, len(checks), *(check.profile_id for check in checks))
        async with self._database.reader(fresh=not request.allow_stale) as conn:
            found = await access.check(conn, list(zip(users, profiles, strict=True)))
        return BatchCheckPermissionsResponse(
            results=[
                PermissionResult(
                    allowed=allowed,
                    profile_type=type_number(kind)
                    if kind
                    else ProfileType.PROFILE_TYPE_UNSPECIFIED,
                )
                for allowed, kind in found
            ]
        )

    async def BatchCheckBlocks(  # noqa: N802
        self, request: BatchCheckBlocksRequest, context: Any
    ) -> BatchCheckBlocksResponse:
        pairs = request.pairs
        first = await _ids(context, len(pairs), *(pair.first_profile_id for pair in pairs))
        second = await _ids(context, len(pairs), *(pair.second_profile_id for pair in pairs))
        async with self._database.transaction() as conn:
            rows = await fetch_all(
                conn,
                """SELECT EXISTS (
                       SELECT 1 FROM blocks b
                       WHERE (b.blocker_profile_id, b.blocked_profile_id)
                             IN ((asked.a, asked.b), (asked.b, asked.a))) AS blocked
                   FROM unnest(%(first)s::uuid[], %(second)s::uuid[])
                        WITH ORDINALITY AS asked (a, b, position)
                   ORDER BY asked.position""",
                first=first,
                second=second,
            )
        return BatchCheckBlocksResponse(
            results=[BlockResult(blocked=row["blocked"]) for row in rows]
        )

    async def BatchListControllers(  # noqa: N802
        self, request: BatchListControllersRequest, context: Any
    ) -> BatchListControllersResponse:
        ids = await _ids(context, len(request.profile_ids), *request.profile_ids)
        async with self._database.transaction() as conn:
            rows = await fetch_all(
                conn,
                """SELECT p.id, coalesce(p.owner_user_id, me.owner_user_id)::text AS user_id
                   FROM profiles p
                   LEFT JOIN band_members m
                          ON m.band_id = p.id AND m.left_at IS NULL AND m.is_admin
                   LEFT JOIN profiles me ON me.id = m.musician_id
                   WHERE p.id = ANY(%(ids)s) AND p.status = 'active'
                   ORDER BY m.joined_at, m.id""",
                ids=ids,
            )
        return BatchListControllersResponse(
            results=[
                ProfileControllers(profile_id=str(wanted), user_ids=_users(rows, wanted))
                for wanted in ids
            ]
        )


def _users(rows: Sequence[dict[str, Any]], profile_id: UUID) -> list[str]:
    return [row["user_id"] for row in rows if row["id"] == profile_id and row["user_id"]]
