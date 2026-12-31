"""The REST side of a service."""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Iterator, MutableMapping
from contextlib import contextmanager
from time import perf_counter
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from opentelemetry.trace import SpanKind
from prometheus_client import Histogram
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from frikkinwave_service import tracing
from frikkinwave_service.errors import Unavailable, is_outage
from frikkinwave_service.logs import Log
from frikkinwave_service.tokens import InvalidToken, TokenVerifier, User

log = Log(__name__)
# At DEBUG it writes down every frame of a socket, and so people's messages.
logging.getLogger("uvicorn.error").setLevel(logging.INFO)
# It writes whole addresses, and those hold what people search for.
logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
DURATION = Histogram("http_request_seconds", "REST requests", ["method", "route", "status"])
# Without the route, or there would be too many combinations.
BY_COUNTRY = Histogram("http_country_seconds", "Until an answer begins", ["country"])
# Replicas lag behind a little. For the next few seconds this browser's reads go to
# the primary, in every service, so people always see what they just changed.
RECENT_WRITE = "recent_write=1; Max-Age=5; Path=/; Secure; HttpOnly; SameSite=Lax"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
METHODS = SAFE_METHODS | {"POST", "PUT", "PATCH", "DELETE"}


class Problem(Exception):
    """An answer the client can act on. code is from the service's OpenAPI file."""

    def __init__(
        self,
        status: int,
        code: str,
        title: str,
        *,
        headers: dict[str, str] | None = None,
        errors: list[dict[str, str]] | None = None,
    ) -> None:
        super().__init__(code)
        self.errors = errors
        self.status = status
        self.code = code
        self.title = title
        self.headers = headers


def invalid(field: str, message: str) -> Problem:
    """For a rule that needs the database, answered like any other wrong field."""
    errors = [{"field": field, "message": message}]
    return Problem(400, "invalid", "Some fields are not valid", errors=errors)


def problem_response(
    status: int,
    code: str,
    title: str,
    *,
    headers: dict[str, str] | None = None,
    **more: object,
) -> JSONResponse:
    return JSONResponse(
        {"title": title, "status": status, "code": code, **more},
        status,
        headers=headers,
        media_type="application/problem+json",
    )


def _problem(_: Request, error: Exception) -> JSONResponse:
    assert isinstance(error, Problem)  # noqa: S101 - registered for this type only
    more = {"errors": error.errors} if error.errors else {}
    return problem_response(error.status, error.code, error.title, headers=error.headers, **more)


def _invalid(_: Request, error: Exception) -> JSONResponse:
    assert isinstance(error, RequestValidationError)  # noqa: S101
    if all(item["loc"][0] == "path" for item in error.errors()):
        return problem_response(404, "not_found", "There is nothing here")  # no such ID can exist
    # Without the values that were sent: they may be private.
    errors = [
        {"field": ".".join(str(part) for part in item["loc"][1:]), "message": item["msg"]}
        for item in error.errors()
    ]
    return problem_response(400, "invalid", "Some fields are not valid", errors=errors)


def _framework(_: Request, error: Exception) -> JSONResponse:
    assert isinstance(error, HTTPException)  # noqa: S101
    code = {404: "not_found", 405: "method_not_allowed"}.get(error.status_code, "refused")
    headers = dict(error.headers) if error.headers else None
    return problem_response(
        error.status_code, code, "This request cannot be handled", headers=headers
    )


class _Observe:
    """Trace, metrics and errors for every request."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        method = scope["method"] if scope["method"] in METHODS else "OTHER"
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        parent = {k: headers[k] for k in ("traceparent", "tracestate") if k in headers}
        # The load balancer writes it. Anybody else could write anything.
        country = headers.get("x-country", "")
        country = country if re.fullmatch("[A-Z]{2}", country) else "unknown"
        status = 0
        started = perf_counter()

        async def watch(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                BY_COUNTRY.labels(country).observe(perf_counter() - started)
                if method not in SAFE_METHODS and status < 300:
                    MutableHeaders(scope=message).append("Set-Cookie", RECENT_WRITE)
            await send(message)

        with tracing.span(method, kind=SpanKind.SERVER, parent=parent) as span:
            try:
                await self._app(scope, receive, watch)
            except Exception as error:
                response = self._failed(error)
                if status:
                    raise  # the answer has begun, so the connection must break
                await response(scope, receive, watch)
            finally:
                route = self._route(scope)
                span.update_name(f"{method} {route}")
                span.set_attribute("http.response.status_code", status)
                DURATION.labels(method, route, status).observe(perf_counter() - started)

    @staticmethod
    def _failed(error: Exception) -> JSONResponse:
        if is_outage(error):
            log.warning("Something this request needs is down", error)
            return problem_response(
                503, "try_again", "Try again soon", headers={"Retry-After": "1"}
            )
        log.error("A request failed", error)
        return problem_response(500, "internal", "Something went wrong")

    @staticmethod
    def _route(scope: MutableMapping[str, Any]) -> str:
        """The pattern, /profiles/{id}, never the address, which holds user data."""
        return str(getattr(scope.get("route"), "path", "unmatched"))


def create_app(title: str) -> FastAPI:
    # The published API is contracts/openapi, so nothing is served from the code.
    app = FastAPI(title=title, openapi_url=None)
    app.add_exception_handler(Problem, _problem)
    app.add_exception_handler(RequestValidationError, _invalid)
    app.add_exception_handler(HTTPException, _framework)
    app.add_middleware(_Observe)
    return app


def signed_in(verifier: TokenVerifier) -> Callable[[Request], Awaitable[User]]:
    """A dependency that needs a valid token, and on every write the CSRF header.

    The two are checked together so that a new endpoint cannot forget one.
    """

    async def check(request: Request) -> User:
        try:
            user = await verifier.verify(request.cookies.get("access_token", ""))
        except InvalidToken:
            raise Problem(401, "sign_in_required", "Sign in first") from None
        if request.method not in SAFE_METHODS and not user.csrf_matches(
            request.headers.get("X-CSRF-Token")
        ):
            raise Problem(403, "csrf_failed", "The X-CSRF-Token header is wrong")
        return user

    return check


def maybe_signed_in(verifier: TokenVerifier) -> Callable[[Request], Awaitable[User | None]]:
    """For public pages that show a little more to some people. Anything wrong with
    the token means a visitor. Only for reads.
    """

    async def check(request: Request) -> User | None:
        try:
            return await verifier.verify(request.cookies.get("access_token", ""))
        except (InvalidToken, Unavailable):
            return None

    return check


def recently_wrote(request: Request) -> bool:
    """Give it to Database.reader."""
    return "recent_write" in request.cookies


class _Server(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield  # runtime.run handles signals for the whole program


class HttpServer:
    def __init__(
        self,
        app: ASGIApp,
        *,
        port: int,
        host: str = "0.0.0.0",  # noqa: S104 - in a container
        sockets: bool = False,  # needs the websockets package
    ) -> None:
        self.started = asyncio.Event()
        self._server = _Server(
            uvicorn.Config(
                app,
                host=host,
                port=port,
                log_config=None,
                access_log=False,
                ws="websockets-sansio" if sockets else "none",
                ws_max_size=65_536,
                # Compression keeps a buffer for each of thousands of connections.
                ws_per_message_deflate=False,
            )
        )

    async def run(self, stop: asyncio.Event) -> None:
        async def follow() -> None:
            while not self._server.started:  # noqa: ASYNC110 - uvicorn offers no event
                await asyncio.sleep(0.01)
            self.started.set()
            await stop.wait()
            self._server.should_exit = True  # finishes requests already in progress

        following = asyncio.create_task(follow())
        try:
            await self._server.serve()
        finally:
            following.cancel()
