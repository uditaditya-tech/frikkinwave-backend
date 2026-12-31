"""gRPC between services. Every call has a deadline and a plan for failure."""

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from enum import Enum
from time import perf_counter
from typing import Any, Literal

import grpc
from google.protobuf.message import Message
from opentelemetry.trace import SpanKind
from prometheus_client import Histogram

from frikkinwave_service import tracing
from frikkinwave_service.errors import Unavailable, is_outage
from frikkinwave_service.logs import Log

log = Log(__name__)
CLIENT = Histogram("grpc_client_seconds", "Calls made", ["method", "result"])
SERVER = Histogram("grpc_server_seconds", "Calls answered", ["method", "status"])

# The other service is slow, down or broken. Any other status, such as
# INVALID_ARGUMENT, is a mistake in our own call and must not be hidden.
FAILURES = frozenset(
    {
        grpc.StatusCode.UNAVAILABLE,
        grpc.StatusCode.DEADLINE_EXCEEDED,
        grpc.StatusCode.RESOURCE_EXHAUSTED,
        grpc.StatusCode.INTERNAL,
        grpc.StatusCode.UNKNOWN,
        grpc.StatusCode.ABORTED,
    }
)


class OnFailure(Enum):
    REFUSE = "refuse"


REFUSE: Literal[OnFailure.REFUSE] = OnFailure.REFUSE
"""Raise Unavailable, which REST answers as 503 try_again. For permission checks."""


def channel(address: str, *, balance: bool = True) -> grpc.aio.Channel:
    """balance spreads calls over every pod of a headless Service. Turned off, one
    long connection sends everything to a single pod, which is an experiment.
    """
    policy = "round_robin" if balance else "pick_first"
    return grpc.aio.insecure_channel(
        address,
        options=[
            ("grpc.service_config", json.dumps({"loadBalancingConfig": [{policy: {}}]})),
            ("grpc.enable_retries", 0),  # call() retries, inside its own deadline
            ("grpc.keepalive_time_ms", 30_000),
            ("grpc.keepalive_timeout_ms", 5_000),
            ("grpc.initial_reconnect_backoff_ms", 100),
            ("grpc.max_reconnect_backoff_ms", 5_000),
            # When a pod is replaced, its address is looked up again. Usually gRPC waits up to
            # 30 seconds before that, and until then every call fails.
            ("grpc.dns_min_time_between_resolutions_ms", 1_000),
        ],
    )


async def call[Q: Message, A: Message](
    method: Callable[..., Awaitable[A]],
    request: Q,
    *,
    deadline: float,
    on_failure: Literal[OnFailure.REFUSE] | Callable[[], Awaitable[A]],
) -> A:
    """deadline and on_failure have no default, so neither can be forgotten.

    deadline covers the whole call in seconds, including one retry when the
    other pod could not be reached. Only for methods that are safe to repeat.
    """
    name = _name(method)
    clock = asyncio.get_running_loop().time
    started = clock()
    failure: grpc.aio.AioRpcError
    with tracing.span(name, kind=SpanKind.CLIENT) as span:
        for last in (False, True):
            left = deadline - (clock() - started)
            try:
                answer = await method(
                    request, timeout=max(left, 0.001), metadata=tuple(tracing.outgoing().items())
                )
            except grpc.aio.AioRpcError as error:
                if error.code() not in FAILURES:
                    CLIENT.labels(name, "error").observe(clock() - started)
                    raise
                failure = error
                if last or error.code() is not grpc.StatusCode.UNAVAILABLE:
                    break
                await asyncio.sleep(min(0.02, max(left, 0)))
            else:
                CLIENT.labels(name, "ok").observe(clock() - started)
                return answer
        result = "refused" if on_failure is REFUSE else "fallback"
        span.set_attribute("rpc.result", result)
        CLIENT.labels(name, result).observe(clock() - started)
        log.warning(
            "A call to another service failed",
            grpc_method=name,
            grpc_status=failure.code().name,
            reason=result,
            duration_ms=round((clock() - started) * 1000),
        )
        if on_failure is REFUSE:
            raise Unavailable from failure
        return await on_failure()


def _name(method: object) -> str:
    raw = getattr(method, "_method", b"unknown")
    return raw.decode() if isinstance(raw, bytes) else str(raw)


class _Observe(grpc.aio.ServerInterceptor):
    """Trace, metrics and errors for every call answered."""

    async def intercept_service(
        self,
        continuation: Callable[[grpc.HandlerCallDetails], Awaitable[Any]],
        handler_call_details: grpc.HandlerCallDetails,
    ) -> Any:
        handler: Any = await continuation(handler_call_details)
        if handler is None or handler.request_streaming or handler.response_streaming:
            return handler
        name = str(handler_call_details.method)
        parent = {
            str(key): str(value)
            for key, value in handler_call_details.invocation_metadata or ()
            if key in {"traceparent", "tracestate"}
        }

        async def answer(request: Message, context: Any) -> Any:
            started = perf_counter()
            status = grpc.StatusCode.OK
            try:
                with tracing.span(name, kind=SpanKind.SERVER, parent=parent):
                    return await handler.unary_unary(request, context)
            except grpc.aio.AbortError:
                status = context.code()
                raise
            except asyncio.CancelledError:
                status = grpc.StatusCode.CANCELLED
                raise
            except Exception as error:
                down = is_outage(error)
                status = grpc.StatusCode.UNAVAILABLE if down else grpc.StatusCode.INTERNAL
                log.error("A call failed", error, grpc_method=name, grpc_status=status.name)
                await context.abort(status, "")
            finally:
                code = getattr(status, "name", "UNKNOWN")
                SERVER.labels(name, code).observe(perf_counter() - started)

        return grpc.unary_unary_rpc_method_handler(
            answer,
            request_deserializer=handler.request_deserializer,
            response_serializer=handler.response_serializer,
        )


class GrpcServer:
    """add registers the services: lambda server: add_XServicer_to_server(X(), server)"""

    def __init__(
        self, *add: Callable[[grpc.aio.Server], None], port: int, finish_within: float = 10
    ) -> None:
        self.started = asyncio.Event()
        self.port = port
        self._add: Sequence[Callable[[grpc.aio.Server], None]] = add
        self._finish_within = finish_within

    async def run(self, stop: asyncio.Event) -> None:
        server = grpc.aio.server(
            interceptors=[_Observe()],
            options=[
                # Makes clients look for new pods now and then.
                ("grpc.max_connection_age_ms", 300_000),
                ("grpc.max_connection_age_grace_ms", 10_000),
                ("grpc.http2.min_ping_interval_without_data_ms", 10_000),
                ("grpc.so_reuseport", 0),
            ],
        )
        for add in self._add:
            add(server)
        self.port = server.add_insecure_port(f"[::]:{self.port}")
        await server.start()
        self.started.set()
        try:
            await stop.wait()
        finally:
            await server.stop(self._finish_within)
