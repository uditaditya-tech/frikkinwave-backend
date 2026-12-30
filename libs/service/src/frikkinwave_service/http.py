"""The REST side of a service."""

import asyncio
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
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from frikkinwave_service import tracing
from frikkinwave_service.errors import is_outage
from frikkinwave_service.logs import Log
from frikkinwave_service.tokens import InvalidToken, TokenVerifier, User

log = Log(__name__)
DURATION = Histogram("http_request_seconds", "REST requests", ["method", "route", "status"])
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
METHODS = SAFE_METHODS | {"POST", "PUT", "PATCH", "DELETE"}


class Problem(Exception):
    """An answer the client can act on. code is from the service's OpenAPI file."""

    def __init__(
        self, status: int, code: str, title: str, *, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.title = title
        self.headers = headers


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
    return problem_response(error.status, error.code, error.title, headers=error.headers)


def _invalid(_: Request, error: Exception) -> JSONResponse:
    assert isinstance(error, RequestValidationError)  # noqa: S101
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
        status = 0
        started = perf_counter()

        async def watch(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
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


class _Server(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield  # runtime.run handles signals for the whole program


class HttpServer:
    def __init__(self, app: ASGIApp, *, port: int, host: str = "0.0.0.0") -> None:  # noqa: S104 - in a container
        self.started = asyncio.Event()
        self._server = _Server(
            uvicorn.Config(app, host=host, port=port, log_config=None, access_log=False)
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
