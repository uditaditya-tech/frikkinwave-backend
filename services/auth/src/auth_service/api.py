"""The REST API in contracts/openapi/auth.yaml."""

import hmac
import json
from datetime import UTC, datetime
from typing import Annotated
from urllib.parse import quote

from fastapi import Depends, FastAPI, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from frikkinwave_service.database import Database
from frikkinwave_service.errors import is_outage
from frikkinwave_service.http import Problem, create_app, problem_response, signed_in
from frikkinwave_service.logs import Log
from frikkinwave_service.tokens import KeySet, TokenVerifier, User
from prometheus_client import Counter
from starlette.middleware.base import RequestResponseEndpoint

from auth_service import accounts, sessions
from auth_service.accounts import Refused
from auth_service.google import FLOW_LIFE, Flow, Google, GoogleFailed
from auth_service.keys import ACCESS_TOKEN_LIFE, SigningKeys
from auth_service.sessions import Refusal, Session
from auth_service.settings import Settings

log = Log(__name__)
SIGN_INS = Counter("sign_ins_total", "Google sign-ins", ["result"])
FLOW_PATH = "/v1/auth/google"
REFRESH_PATH = "/v1/auth"


def safe_path(return_to: str) -> str:
    """Only a path inside the web app. Browsers read //host and /\\host as another site."""
    if (
        len(return_to) > 500
        or not return_to.startswith("/")
        or return_to[1:2] in {"/", "\\"}
        or any(ord(letter) < 32 for letter in return_to)
    ):
        return "/"
    return return_to


class Cookies:
    def __init__(self, domain: str | None) -> None:
        self._domain = domain

    def access(self, response: Response, token: str) -> None:
        response.set_cookie(
            "access_token", token, max_age=int(ACCESS_TOKEN_LIFE.total_seconds()),
            secure=True, httponly=True, samesite="lax",
        )  # fmt: skip

    def refresh(self, response: Response, session: Session, token: str) -> None:
        response.set_cookie(
            "refresh_token", token, max_age=self._left(session), path=REFRESH_PATH,
            secure=True, httponly=True, samesite="strict",
        )  # fmt: skip

    def csrf(self, response: Response, session: Session, token: str) -> None:
        # Readable by scripts, and on the parent domain, so the web app can copy it.
        response.set_cookie(
            "csrf_token", token, max_age=self._left(session), domain=self._domain,
            secure=True, httponly=False, samesite="lax",
        )  # fmt: skip

    def flow(self, response: Response, value: str) -> None:
        response.set_cookie(
            "oauth_flow", value, max_age=FLOW_LIFE, path=FLOW_PATH,
            secure=True, httponly=True, samesite="lax",
        )  # fmt: skip

    @staticmethod
    def clear_flow(response: Response) -> None:
        response.delete_cookie("oauth_flow", path=FLOW_PATH, secure=True, httponly=True)

    def clear[R: Response](self, response: R) -> R:
        response.delete_cookie("access_token", secure=True, httponly=True)
        response.delete_cookie("refresh_token", path=REFRESH_PATH, secure=True, httponly=True)
        response.delete_cookie("csrf_token", domain=self._domain, secure=True)
        return response

    @staticmethod
    def _left(session: Session) -> int:
        return max(int((session.expires_at - datetime.now(UTC)).total_seconds()), 0)


def create(settings: Settings, database: Database, keys: SigningKeys) -> FastAPI:
    app = create_app("auth")
    google = Google(settings)
    cookies = Cookies(settings.cookie_domain)
    published = json.dumps(keys.published)
    # Its own tokens, checked like everywhere else, without asking itself over HTTP.
    own_keys = KeySet("", fetch=lambda _: published.encode())
    verifier = TokenVerifier(own_keys, issuer=settings.issuer, audience=settings.audience)
    SignedIn = Annotated[User, Depends(signed_in(verifier))]  # noqa: N806 - a type

    @app.middleware("http")
    async def never_cached(request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    def to_web(path: str) -> RedirectResponse:
        return RedirectResponse(settings.web_url + quote(path, safe="/?&=%#:+,;@~!$'()*"), 302)

    def failed(code: str) -> RedirectResponse:
        SIGN_INS.labels(code).inc()
        response = to_web(f"/sign-in?error={code}")
        cookies.clear_flow(response)
        return response

    @app.get("/.well-known/jwks.json")
    async def get_signing_keys() -> Response:
        return Response(
            published,
            media_type="application/json",
            headers={"Cache-Control": "public, max-age=300"},
        )

    @app.get("/v1/auth/google/start")
    async def start_google_sign_in(return_to: str = "/") -> Response:
        if not google.is_set_up:
            return failed("google_failed")
        flow = Flow.begin(safe_path(return_to))
        response = RedirectResponse(google.address(flow), 302)
        cookies.flow(response, google.seal(flow))
        return response

    @app.get("/v1/auth/google/callback")
    async def finish_google_sign_in(
        request: Request, state: str = "", code: str = "", error: str = ""
    ) -> Response:
        flow = google.open(request.cookies.get("oauth_flow", ""))
        # Without this check, somebody could sign this browser in to their account.
        if flow is None or not hmac.compare_digest(flow.state.encode(), state.encode()):
            return failed("flow_expired")
        if error or not code:
            return failed("cancelled" if error == "access_denied" else "google_failed")
        try:
            person = await google.person(code, flow)
        except GoogleFailed:
            return failed("google_failed")
        if not person.email_verified:
            return failed("email_unverified")
        try:
            result = await accounts.sign_in(database, person)
        except Exception as down:
            if not is_outage(down):
                raise
            log.warning("Sign-in could not be saved", down)
            return failed("try_again")
        if isinstance(result, Refused):
            return failed(result.value)
        SIGN_INS.labels("ok").inc()
        response = to_web(flow.return_to)
        cookies.clear_flow(response)
        cookies.access(response, keys.access_token(result.session))
        cookies.refresh(response, result.session, result.refresh_token)
        cookies.csrf(response, result.session, result.csrf_token)
        return response

    def csrf_header(request: Request) -> str:
        """Another site can post here, but cannot add this header. So it can neither
        refresh or end a session, nor have the cookies cleared.
        """
        header = request.headers.get("X-CSRF-Token")
        if not header:
            raise Problem(403, "csrf_failed", "The X-CSRF-Token header is missing")
        return header

    Csrf = Annotated[str, Depends(csrf_header)]  # noqa: N806 - a type

    @app.post("/v1/auth/refresh")
    async def refresh_session(request: Request, csrf: Csrf) -> Response:
        async with database.transaction() as conn:
            result = await sessions.refresh(conn, request.cookies.get("refresh_token", ""), csrf)
        if result is Refusal.CSRF:
            raise Problem(403, "csrf_failed", "The X-CSRF-Token header is wrong")
        if isinstance(result, Refusal):
            ended = problem_response(401, "session_ended", "Sign in again")
            return cookies.clear(ended)
        response = Response(status_code=204)
        cookies.access(response, keys.access_token(result.session))
        if result.refresh_token:
            cookies.refresh(response, result.session, result.refresh_token)
        return response

    @app.post("/v1/auth/logout")
    async def log_out(request: Request, csrf: Csrf) -> Response:
        async with database.transaction() as conn:
            refusal = await sessions.end(conn, request.cookies.get("refresh_token", ""), csrf)
        if refusal:
            raise Problem(403, "csrf_failed", "The X-CSRF-Token header is wrong")
        return cookies.clear(Response(status_code=204))

    @app.post("/v1/auth/logout-all")
    async def log_out_everywhere(user: SignedIn) -> Response:
        async with database.transaction() as conn:
            await accounts.lock(conn, user.id)
            await sessions.end_all(conn, user.id)
        return cookies.clear(Response(status_code=204))

    def signed_out() -> Problem:
        """A token can outlive a ban or a deletion by up to 15 minutes. Not here."""
        return Problem(401, "sign_in_required", "Sign in first")

    @app.get("/v1/me")
    async def get_me(user: SignedIn) -> Response:
        async with database.transaction() as conn:
            row = await (
                await conn.execute(
                    "SELECT email, created_at FROM users WHERE id = %s AND status = 'active'",
                    (user.id,),
                )
            ).fetchone()
        if row is None:
            raise signed_out()
        return JSONResponse({"id": str(user.id), "email": row[0], "created_at": row[1].isoformat()})

    @app.delete("/v1/me")
    async def delete_me(user: SignedIn) -> Response:
        async with database.transaction() as conn:
            if not await accounts.request_deletion(conn, user.id):
                raise signed_out()
        return cookies.clear(Response(status_code=202))

    return app
