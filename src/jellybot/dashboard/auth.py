"""Owner dashboard authentication: token login, in-memory sessions, CSRF.

* Enabled only when `settings.dashboard_token` has at least MIN_TOKEN_CHARS characters; otherwise every /ui
  route answers 404 (checked per request in routes.py).
* Sessions live in memory: bounded (MAX_SESSIONS, the oldest is evicted), expired ones purged on access.
  A restart logs the owner out, which is intended.
* Cookie `jb_session`: HttpOnly, SameSite=Strict, Path=/ui. No Secure flag: the dashboard is served over plain
  HTTP on the LAN or through an SSH tunnel (docs/DASHBOARD.md).
* Every POST under /ui/api/ except login must echo the session's csrf value in `X-Jellybot-CSRF`.
* Failed logins go through `api.app.FailedAuthLimiter` (10 failures / 60 s block the host for 60 s).
"""

from __future__ import annotations

import hmac
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from ..api.app import FailedAuthLimiter
from ..sanitize import register_secret

COOKIE_NAME = "jb_session"
COOKIE_PATH = "/ui"
CSRF_HEADER = "X-Jellybot-CSRF"
MIN_TOKEN_CHARS = 16
MAX_SESSIONS = 50


@dataclass(slots=True)
class Session:
    csrf: str
    expires: float


class SessionStore:
    """Bounded in-memory session table keyed by the random session id."""

    def __init__(self, *, ttl_s: float, max_sessions: int = MAX_SESSIONS, clock: Callable[[], float] = time.time):
        self.ttl_s = ttl_s
        self.max_sessions = max_sessions
        self._clock = clock
        self._items: dict[str, Session] = {}

    def __len__(self) -> int:
        return len(self._items)

    def _purge(self) -> None:
        now = self._clock()
        for sid in [sid for sid, s in self._items.items() if s.expires <= now]:
            del self._items[sid]

    def create(self) -> tuple[str, str]:
        """Returns (session id, csrf token). Evicts the session closest to expiry when full."""
        self._purge()
        while len(self._items) >= self.max_sessions:
            oldest = min(self._items, key=lambda k: self._items[k].expires)
            del self._items[oldest]
        sid = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        self._items[sid] = Session(csrf=csrf, expires=self._clock() + self.ttl_s)
        return sid, csrf

    def get(self, sid: str | None) -> Session | None:
        self._purge()
        if not sid:
            return None
        return self._items.get(sid)

    def drop(self, sid: str | None) -> None:
        if sid:
            self._items.pop(sid, None)


class DashboardAuth:
    """Token check, session table, cookie and CSRF helpers. One instance per dashboard app."""

    def __init__(self, settings: Any, *, limiter: FailedAuthLimiter | None = None,
                 clock: Callable[[], float] = time.time):
        self._token = settings.dashboard_token.get_secret_value()
        register_secret(self._token)
        self.enabled = len(self._token) >= MIN_TOKEN_CHARS
        self.ttl_s = max(1, int(settings.dashboard_session_hours)) * 3600
        self.sessions = SessionStore(ttl_s=self.ttl_s, clock=clock)
        self.limiter = limiter or FailedAuthLimiter()

    def token_matches(self, provided: str) -> bool:
        """Constant-time comparison. False whenever the dashboard is disabled."""
        return self.enabled and hmac.compare_digest(provided.encode(), self._token.encode())

    def session_for(self, request: Request) -> Session | None:
        return self.sessions.get(request.cookies.get(COOKIE_NAME))

    @staticmethod
    def csrf_ok(request: Request, session: Session) -> bool:
        provided = request.headers.get(CSRF_HEADER, "")
        return hmac.compare_digest(provided.encode(), session.csrf.encode())

    def set_cookie(self, response: Response, sid: str) -> None:
        response.set_cookie(COOKIE_NAME, sid, max_age=self.ttl_s, path=COOKIE_PATH, httponly=True,
                            samesite="strict")

    @staticmethod
    def clear_cookie(response: Response) -> None:
        response.delete_cookie(COOKIE_NAME, path=COOKIE_PATH, httponly=True, samesite="strict")
