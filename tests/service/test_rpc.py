"""Calls between services, against a real gRPC server that can misbehave."""

import asyncio
import socket
import struct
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


class Names(asyncio.DatagramProtocol):
    """A name server that knows one address, as Kubernetes does for a service with one pod."""

    def __init__(self, address: str) -> None:
        self.address = address

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        assert isinstance(transport, asyncio.DatagramTransport)
        self._transport = transport

    def datagram_received(self, data: bytes, addr: Any) -> None:
        end = data.index(0, 12) + 5  # the name, its type and its class
        asked = struct.unpack("!H", data[end - 4 : end - 2])[0]
        is_new = ":" in self.address
        found = b""
        if asked == (28 if is_new else 1):
            raw = socket.inet_pton(socket.AF_INET6 if is_new else socket.AF_INET, self.address)
            found = struct.pack("!HHHIH", 0xC00C, asked, 1, 1, len(raw)) + raw
        head = data[:2] + struct.pack("!HHHHH", 0x8180, 1, bool(found), 0, 0)
        self._transport.sendto(head + data[12:end] + found, addr)


async def test_a_replaced_pod_is_found_at_its_new_address() -> None:
    """gRPC's own setting is to ask for addresses every 30 seconds at most. Until then, every
    call fails, although the new pod is ready.
    """

    async def pod(host: str, port: int = 0) -> tuple[grpc.aio.Server, int]:
        server = grpc.aio.server()
        add_ProfileServiceServicer_to_server(Profile(), server)
        port = server.add_insecure_port(f"{host}:{port}")
        await server.start()
        return server, port

    old, port = await pod("127.0.0.1")
    new, _ = await pod("[::1]", port)
    names = Names("127.0.0.1")
    dns, _ = await asyncio.get_running_loop().create_datagram_endpoint(
        lambda: names, local_addr=("127.0.0.1", 0)
    )
    where = f"dns://127.0.0.1:{dns.get_extra_info('sockname')[1]}/profile.test:{port}"
    try:
        async with channel(where) as connection:
            stub: ProfileServiceAsyncStub = ProfileServiceStub(connection)
            await call(stub.BatchGetProfiles, REQUEST, deadline=5, on_failure=REFUSE)
            names.address = "::1"
            await old.stop(0)
            started = perf_counter()
            while True:
                try:
                    await call(stub.BatchGetProfiles, REQUEST, deadline=0.2, on_failure=REFUSE)
                    break
                except Unavailable:
                    assert perf_counter() - started < 5, "still calls the old address"
                    await asyncio.sleep(0.05)
    finally:
        dns.close()
        await old.stop(0)
        await new.stop(0)
