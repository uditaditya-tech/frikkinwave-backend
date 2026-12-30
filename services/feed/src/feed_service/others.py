"""What Feed asks Profile and Social while it fills feeds.

Nobody is waiting for these answers. So the deadlines are longer than for a page, and a
service that is down means: wait, and try the event again.
"""

from collections.abc import Sequence
from uuid import UUID

import grpc
from frikkinwave.common.v1.types_pb2 import PublicLocation, Target, TargetType
from frikkinwave.profile.v1.profile_service_pb2 import BatchGetProfilesRequest
from frikkinwave.profile.v1.profile_service_pb2_grpc import ProfileServiceStub
from frikkinwave.social.v1.social_service_pb2 import (
    BatchGetEngagementRequest,
    BatchGetFollowerCountsRequest,
    ListFollowersRequest,
)
from frikkinwave.social.v1.social_service_pb2_grpc import SocialServiceStub
from frikkinwave_service.rpc import REFUSE, call

MOST = 200
PAGE = 5000

type Followed = tuple[str, UUID]  # what people follow: a profile or a concert
type Place = tuple[str | None, str | None]


def target(followed: Followed) -> Target:
    kind, found = followed
    return Target(type=TargetType.Value(f"TARGET_TYPE_{kind.upper()}"), id=str(found))


def followed(found: Target) -> Followed:
    return TargetType.Name(found.type).removeprefix("TARGET_TYPE_").lower(), UUID(found.id)


def place(location: PublicLocation) -> Place:
    """Written the same way however somebody typed it, because it is only compared."""
    return " ".join(location.city.split()).casefold() or None, location.country or None


class Others:
    def __init__(
        self, profile: grpc.aio.Channel, social: grpc.aio.Channel, *, deadline: float = 2
    ) -> None:
        self._profile = ProfileServiceStub(profile)
        self._social = SocialServiceStub(social)
        self._deadline = deadline

    async def place_of(self, profile_id: UUID) -> Place:
        """Nowhere, if the profile is hidden or gone."""
        answer = await call(
            self._profile.BatchGetProfiles,
            BatchGetProfilesRequest(profile_ids=[str(profile_id)]),
            deadline=self._deadline,
            on_failure=REFUSE,
        )
        return place(answer.profiles[0].location) if answer.profiles else (None, None)

    async def follower_counts(self, targets: Sequence[Followed]) -> list[int]:
        counts: list[int] = []
        for start in range(0, len(targets), MOST):
            answer = await call(
                self._social.BatchGetFollowerCounts,
                BatchGetFollowerCountsRequest(targets=map(target, targets[start : start + MOST])),
                deadline=self._deadline,
                on_failure=REFUSE,
            )
            counts += answer.counts
        return counts

    async def still_followed(self, follower: UUID, targets: Sequence[Followed]) -> set[Followed]:
        found: set[Followed] = set()
        for start in range(0, len(targets), MOST):
            some = targets[start : start + MOST]
            answer = await call(
                self._social.BatchGetEngagement,
                BatchGetEngagementRequest(
                    viewer_profile_id=str(follower), targets=map(target, some)
                ),
                deadline=self._deadline,
                on_failure=REFUSE,
            )
            both = zip(some, answer.results, strict=True)
            found |= {one for one, result in both if result.followed_by_viewer}
        return found

    async def followers(self, found: Target, page_token: str) -> tuple[list[str], str]:
        answer = await call(
            self._social.ListFollowers,
            ListFollowersRequest(target=found, page_size=PAGE, page_token=page_token),
            deadline=self._deadline,
            on_failure=REFUSE,
        )
        return list(answer.follower_profile_ids), answer.next_page_token
