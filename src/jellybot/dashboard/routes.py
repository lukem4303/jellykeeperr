"""HTTP routes for the owner dashboard (`/ui`) and the Prometheus endpoint (`/metrics`). See docs/DASHBOARD.md.

* Every /ui route answers 404 unless `dashboard_token` has at least 16 characters.
* Every /ui response carries Cache-Control: no-store and the CSP / nosniff / Referrer-Policy headers.
* Static files: whitelist only (index.html, app.js, app.css). Anything else under /ui is a 404.
* JSON request bodies are capped at 4 KB. Session-bound POSTs require the X-Jellybot-CSRF header.
* `/metrics` uses the Hermes API bearer token (`api_token`), is throttled like the API, and is 404 when
  `metrics_enabled` is false or `api_token` is empty.

The widgets and metrics modules are imported lazily; while they do not exist the routes answer 503.
"""

from __future__ import annotations

import hmac
import json
import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import BaseRoute, Route

from .. import __version__
from ..api.app import ApiError, FailedAuthLimiter, client_host
from . import onboarding
from .auth import COOKIE_NAME, DashboardAuth, Session
from .types import DashboardContext

log = logging.getLogger(__name__)

MAX_JSON_BODY = 4 * 1024
STATIC_DIR = Path(__file__).parent / "static"
STATIC_FILES: dict[str, str] = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
}
UI_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                               "frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
NOT_AVAILABLE = {"error": "not available yet"}

Handler = Callable[[Request, Session | None], Awaitable[Response]]


def _json(data: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status)


async def _json_body(request: Request) -> dict:
    cl = request.headers.get("content-length")
    if cl is not None:
        if not cl.isdigit():
            raise ApiError(400, "bad content-length")
        if int(cl) > MAX_JSON_BODY:
            raise ApiError(413, "body too large")
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > MAX_JSON_BODY:
            raise ApiError(413, "body too large")
    if not buf:
        return {}
    try:
        data = json.loads(bytes(buf))
    except ValueError as e:
        raise ApiError(400, "invalid JSON") from e
    if not isinstance(data, dict):
        raise ApiError(400, "JSON object expected")
    return data


def _static(name: str) -> Response:
    path = STATIC_DIR / name
    if name not in STATIC_FILES or not path.is_file():
        raise ApiError(404, "not found")
    return Response(path.read_bytes(), media_type=STATIC_FILES[name])


def build_routes(ctx: DashboardContext) -> list[BaseRoute]:
    """Routes for the dashboard and /metrics. One call per app: the session table lives in the closures."""
    auth = DashboardAuth(ctx.settings)
    repo = ctx.repo
    metrics_limiter = FailedAuthLimiter()

    def ui(fn: Handler, *, session: bool = False, csrf: bool = False) -> Callable[[Request], Awaitable[Response]]:
        """Wrap a /ui handler: 404 when disabled, session/CSRF checks, JSON errors, security headers."""

        async def endpoint(request: Request) -> Response:
            resp: Response
            if not auth.enabled:
                resp = _json({"error": "not found"}, 404)
            else:
                try:
                    sess: Session | None = None
                    if session or csrf:
                        sess = auth.session_for(request)
                        if sess is None:
                            raise ApiError(401, "unauthorized")
                        if csrf and not auth.csrf_ok(request, sess):
                            raise ApiError(403, "csrf token missing or wrong")
                    resp = await fn(request, sess)
                except ApiError as e:
                    resp = _json({"error": e.error, **e.extra}, e.status)
                except onboarding.StepError as e:
                    resp = _json({"error": e.error}, e.status)
                except Exception:
                    log.exception("dashboard handler %s failed", fn.__name__)
                    resp = _json({"error": "internal error"}, 500)
            for k, v in UI_HEADERS.items():
                resp.headers[k] = v
            return resp

        endpoint.__name__ = fn.__name__
        return endpoint

    # --- static -----------------------------------------------------------------------------
    async def index(request: Request, _: Session | None) -> Response:
        return _static("index.html")

    async def static_file(request: Request, _: Session | None) -> Response:
        return _static(request.path_params["name"])

    async def not_found(request: Request, _: Session | None) -> Response:
        raise ApiError(404, "not found")

    async def ui_redirect(request: Request, _: Session | None) -> Response:
        # Without the trailing slash the relative asset URLs in index.html would resolve outside /ui/.
        return RedirectResponse("/ui/", status_code=307)

    # --- auth -------------------------------------------------------------------------------
    async def login(request: Request, _: Session | None) -> Response:
        host = client_host(request)
        if auth.limiter.is_blocked(host):
            raise ApiError(429, "too many failed attempts; wait a minute")
        body = await _json_body(request)
        token = body.get("token")
        if not isinstance(token, str) or not token:
            raise ApiError(400, "token required")
        if not auth.token_matches(token):
            auth.limiter.record_failure(host)
            await repo.audit("dashboard", "dashboard.login_failed", None, {"host": host})
            raise ApiError(401, "invalid token")
        sid, csrf = auth.sessions.create()
        await repo.audit("dashboard", "dashboard.login_ok", None, {"host": host})
        resp = _json({"csrf": csrf})
        auth.set_cookie(resp, sid)
        return resp

    async def logout(request: Request, _: Session | None) -> Response:
        auth.sessions.drop(request.cookies.get(COOKIE_NAME))
        resp = _json({"ok": True})
        auth.clear_cookie(resp)
        return resp

    async def session_info(request: Request, sess: Session | None) -> Response:
        assert sess is not None
        return _json({
            "authenticated": True,
            "csrf": sess.csrf,
            "onboarding_complete": await onboarding.is_complete(ctx),
            "dry_run": ctx.settings.dry_run,
            "version": __version__,
        })

    # --- onboarding -------------------------------------------------------------------------
    async def onboarding_view(request: Request, _: Session | None) -> Response:
        return _json(await onboarding.view(ctx))

    async def onboarding_test(request: Request, _: Session | None) -> Response:
        return _json(await onboarding.run_test(ctx, request.path_params["step_id"]))

    async def onboarding_start(request: Request, _: Session | None) -> Response:
        return _json(await onboarding.run_start(ctx, request.path_params["step_id"]))

    async def onboarding_skip(request: Request, _: Session | None) -> Response:
        return _json(await onboarding.skip(ctx, request.path_params["step_id"]))

    async def onboarding_reset(request: Request, _: Session | None) -> Response:
        await onboarding.reset(ctx)
        return _json(await onboarding.view(ctx))

    # --- monitoring -------------------------------------------------------------------------
    async def dashboard_view(request: Request, _: Session | None) -> Response:
        if not await onboarding.is_complete(ctx):
            raise ApiError(409, "onboarding incomplete")
        try:
            from .widgets import collect_widgets
        except ImportError:
            return _json(NOT_AVAILABLE, 503)
        widgets = await collect_widgets(ctx)
        return _json({"generated_at": time.time(), "widgets": [w.to_dict() for w in widgets]})

    # --- /metrics (not under /ui: bearer api token, its own status codes) -----------------
    async def metrics(request: Request) -> Response:
        s = ctx.settings
        token = s.api_token.get_secret_value()
        if not s.metrics_enabled or not token:
            return _json({"error": "not found"}, 404)
        host = client_host(request)
        resp: Response
        try:
            if metrics_limiter.is_blocked(host):
                raise ApiError(429, "too many failed attempts; wait a minute")
            scheme, _, cred = request.headers.get("authorization", "").partition(" ")
            if scheme.lower() != "bearer" or not hmac.compare_digest(cred.strip().encode(), token.encode()):
                metrics_limiter.record_failure(host)
                raise ApiError(401, "unauthorized")
            try:
                from .metrics import render_prometheus
            except ImportError:
                resp = _json(NOT_AVAILABLE, 503)
            else:
                resp = Response(await render_prometheus(ctx), media_type="text/plain; version=0.0.4; charset=utf-8")
        except ApiError as e:
            resp = _json({"error": e.error, **e.extra}, e.status)
            if e.status == 401:
                resp.headers["WWW-Authenticate"] = "Bearer"
        except Exception:
            log.exception("metrics rendering failed")
            resp = _json({"error": "internal error"}, 500)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    routes: list[BaseRoute] = [
        Route("/ui", ui(ui_redirect)),
        Route("/ui/", ui(index), methods=["GET"]),
        Route("/ui/static/{name}", ui(static_file), methods=["GET"]),
        Route("/ui/api/login", ui(login), methods=["POST"]),
        Route("/ui/api/logout", ui(logout, session=True, csrf=True), methods=["POST"]),
        Route("/ui/api/session", ui(session_info, session=True), methods=["GET"]),
        Route("/ui/api/onboarding", ui(onboarding_view, session=True), methods=["GET"]),
        Route("/ui/api/onboarding/reset", ui(onboarding_reset, session=True, csrf=True), methods=["POST"]),
        Route("/ui/api/onboarding/{step_id}/test", ui(onboarding_test, session=True, csrf=True), methods=["POST"]),
        Route("/ui/api/onboarding/{step_id}/start", ui(onboarding_start, session=True, csrf=True), methods=["POST"]),
        Route("/ui/api/onboarding/{step_id}/skip", ui(onboarding_skip, session=True, csrf=True), methods=["POST"]),
        Route("/ui/api/dashboard", ui(dashboard_view, session=True), methods=["GET"]),
        Route("/metrics", metrics, methods=["GET"]),
        # Catch-all last: any other /ui path (and any other method on a /ui path) is a plain 404 with headers.
        Route("/ui/{rest:path}", ui(not_found)),
    ]
    return routes
