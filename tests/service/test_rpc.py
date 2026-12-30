"""Calls between services, against a real gRPC server that can misbehave."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from time import perf_counter
from typing import TYPE_CHECKING, Any

import grpc
import psycopg
import pytest
from frikkinwave.profile.v1.profile_service_pb2 import (
    BatchGetProfilesRequest,
    BatchGetProfilesResponse,
    ProfileSummary,
)
from frikkinwave.profile.v1.profile_service_pb2_grpc import (
    ProfileServiceServicer,
    ProfileServiceStub,
    add_ProfileServiceServicer_to_server,
)
from frikkinwave_service.errors import Unavailable
from frikkinwave_service.rpc import REFUSE, GrpcServer, call, channel

if TYPE_CHECKING:
    from frikkinwave.profile.v1.profile_service_pb2_grpc import ProfileServiceAsyncStub

pytestmark = pytest.mark.anyio
REQUEST = BatchGetProfilesRequest(profile_ids=["a"])
CACHED = BatchGetProfilesResponse(profiles=[ProfileSummary(handle="cached")])


class Profile(ProfileServiceServicer):
    def __init__(self) -> None:
        self.calls = 0
        self.delay = 0.0
        self.error: Exception | None = None
        self.status: grpc.StatusCode | None = None

    async def BatchGetProfiles(  # noqa: N802 - gRPC's name
        self, request: BatchGetProfilesRequest, context: Any
    ) -> BatchGetProfilesResponse:
        self.calls += 1
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        if self.status:
            await context.abort(self.status, "no")
        return BatchGetProfilesResponse(profiles=[ProfileSummary(handle=request.profile_ids[0])])

    async def _not_used(self, request: Any, context: Any) -> Any:
        raise NotImplementedError

    BatchCheckPermissions = BatchCheckBlocks = BatchListControllers = _not_used


@asynccontextmanager
async def serving(profile: Profile) -> AsyncIterator["ProfileServiceAsyncStub"]:
    stop = asyncio.Event()
    server = GrpcServer(lambda s: add_ProfileServiceServicer_to_server(profile, s), port=0)
    task = asyncio.create_task(server.run(stop))
    await server.started.wait()
    async with channel(f"127.0.0.1:{server.port}") as connection:
        yield ProfileServiceStub(connection)
    stop.set()
    await task


async def cached() -> BatchGetProfilesResponse:
    return CACHED


async def test_an_answer_in_time_is_used() -> None:
    async with serving(Profile()) as stub:
        answer = await call(stub.BatchGetProfiles, REQUEST, deadline=1, on_failure=REFUSE)
    assert answer.profiles[0].handle == "a"


async def test_a_slow_call_ends_at_its_deadline() -> None:
    profile = Profile()
    profile.delay = 5
    async with serving(profile) as stub:
        # Opens the connection first, so that only the call is timed.
        profile.delay = 0
        await call(stub.BatchGetProfiles, REQUEST, deadline=1, on_failure=REFUSE)
        profile.delay = 5
        started = perf_counter()
        assert await call(stub.BatchGetProfiles, REQUEST, deadline=0.2, on_failure=cached) == CACHED
        with pytest.raises(Unavailable):
            await call(stub.BatchGetProfiles, REQUEST, deadline=0.2, on_failure=REFUSE)
        assert 0.35 < perf_counter() - started < 0.8


@pytest.mark.parametrize(
    "error", [RuntimeError("private words"), psycopg.OperationalError("private words")]
)
async def test_a_broken_service_counts_as_a_failure(error: Exception) -> None:
    profile = Profile()
    profile.error = error
    async with serving(profile) as stub:
        assert await call(stub.BatchGetProfiles, REQUEST, deadline=1, on_failure=cached) == CACHED
        with pytest.raises(grpc.aio.AioRpcError) as caught:
            await stub.BatchGetProfiles(REQUEST)
        assert "private" not in str(caught.value.details())


async def test_nothing_listening_is_tried_twice_within_the_deadline() -> None:
    async with channel("127.0.0.1:1") as connection:
        started = perf_counter()
        stub = ProfileServiceStub(connection)
        assert await call(stub.BatchGetProfiles, REQUEST, deadline=0.3, on_failure=cached) == CACHED
        assert perf_counter() - started < 0.6


async def test_our_own_mistake_is_not_hidden_by_the_fallback() -> None:
    profile = Profile()
    profile.status = grpc.StatusCode.INVALID_ARGUMENT
    async with serving(profile) as stub:
        with pytest.raises(grpc.aio.AioRpcError):
            await call(stub.BatchGetProfiles, REQUEST, deadline=1, on_failure=cached)
    assert profile.calls == 1
