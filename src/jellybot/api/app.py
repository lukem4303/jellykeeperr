"""Private HTTP API for the Hermes skill (and, in phase 3, the Seerr webhook).

* Bearer token (`settings.api_token`, constant-time compare). Empty token = API disabled (403) except /healthz.
* Request bodies are capped at MAX_BODY_BYTES (413).
* Read endpoints return sanitized, limited fields (no requester ids, no raw release guids, no hashes).
* Hermes can submit requests (always pending owner approval) and create *proposals*; approving happens only
  through Jellykeeperr's Telegram buttons. There is deliberately no route that approves, rejects, grabs, deletes
  or changes settings.

`pipeline_hooks` (optional mapping) lets other streams plug in without changing this module:
    "diagnostics": async (RequestRow) -> dict      extra live diagnostics (queue/client), sanitized here
    "seerr_webhook": async (dict) -> dict          phase-3 Seerr ingest (only when settings.seerr_enabled)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..core import OFFLINE_MESSAGE, Core
from ..db import ACTIVE_STATES, RequestRow
from ..dispatcher.schema import HermesResponse, ResponseRejected, validate_for_event
from ..models import (
    TERMINAL_STATES,
    ApprovalKind,
    ApprovalStatus,
    MediaType,
    RequestSource,
)
from ..models import (
    RequestState as S,
)
from ..sanitize import clean_user_text, redact
from ..state_machine import PUBLIC_LABEL, is_cancellable

if TYPE_CHECKING:  # pragma: no cover - imported lazily in create_app to keep the module graph acyclic
    from ..dashboard.types import DashboardContext

log = logging.getLogger(__name__)

MAX_BODY_BYTES = 64 * 1024
HERMES_ACTOR = "hermes"
HERMES_REQUESTER_ID = "hermes"
MAX_HERMES_PROPOSALS_PER_HOUR = 5  # per request; prevents card spam

_PUBLIC_ID = re.compile(r"^[Rr][0-9]{1,10}$")
_EVENT_ID = re.compile(r"^E[0-9a-f]{8,32}$")

# Request states in which Hermes may propose each kind (owner still approves).
# Mirrors what the pipeline consumes and what state_machine.py allows: retries only restart a FAILED request
# (FAILED -> SEARCHING), alternatives only from states that can legally go back to SEARCHING.
PROPOSABLE: dict[str, frozenset[S]] = {
    "exception": frozenset({S.AWAITING_EXCEPTION}),
    "retry": frozenset({S.FAILED}),
    "alternative": frozenset({S.AWAITING_APPROVAL, S.AWAITING_EXCEPTION, S.QUEUED, S.DOWNLOADING, S.STALLED,
                              S.FAILED}),
    "cancel": frozenset(s for s in S if is_cancellable(s)),
}

# Hermes may submit at most this many requests per rolling hour (each one creates an owner approval card).
MAX_HERMES_SUBMITS_PER_HOUR = 10

# Fields copied from a system-created release entry into a Hermes exception proposal.
RELEASE_FIELDS = ("guid", "indexer_id", "title", "size_bytes", "seeders", "resolution", "codec", "source",
                  "languages", "indexer", "full_season", "season_number", "year", "violations", "protocol")


AUTH_FAIL_LIMIT = 10  # failed bearer/webhook attempts from one client host ...
AUTH_FAIL_WINDOW_S = 60.0  # ... within this window ...
AUTH_BLOCK_S = 60.0  # ... block that host (429) for this long
AUTH_TRACKED_HOSTS = 1000  # memory bound for the per-host tables


class ApiError(Exception):
    def __init__(self, status: int, error: str, **extra: Any):
        super().__init__(error)
        self.status = status
        self.error = error
        self.extra = extra


class FailedAuthLimiter:
    """In-memory, bounded per-client-host throttle for failed authentication (F-12).

    `limit` failures within `window_s` block the host for `block_s`; blocked hosts get 429 for every
    authenticated route. Tables never exceed `max_hosts` entries (expired ones go first, then oldest).
    """

    def __init__(self, *, limit: int = AUTH_FAIL_LIMIT, window_s: float = AUTH_FAIL_WINDOW_S,
                 block_s: float = AUTH_BLOCK_S, max_hosts: int = AUTH_TRACKED_HOSTS,
                 clock: Callable[[], float] = time.monotonic):
        self.limit = limit
        self.window_s = window_s
        self.block_s = block_s
        self.max_hosts = max_hosts
        self._clock = clock
        self._fails: dict[str, list[float]] = {}
        self._blocked: dict[str, float] = {}

    def is_blocked(self, host: str) -> bool:
        until = self._blocked.get(host)
        if until is None:
            return False
        if self._clock() < until:
            return True
        del self._blocked[host]
        return False

    def record_failure(self, host: str) -> None:
        now = self._clock()
        recent = [t for t in self._fails.pop(host, []) if now - t < self.window_s]
        recent.append(now)
        if len(recent) >= self.limit:
            self._blocked[host] = now + self.block_s
        else:
            self._fails[host] = recent
        self._bound(now)

    def _bound(self, now: float) -> None:
        if len(self._fails) + len(self._blocked) <= self.max_hosts:
            return
        for host, until in list(self._blocked.items()):
            if now >= until:
                del self._blocked[host]
        for host, times in list(self._fails.items()):
            if not times or now - times[-1] >= self.window_s:
                del self._fails[host]
        while len(self._fails) + len(self._blocked) > self.max_hosts:
            if self._fails:
                self._fails.pop(next(iter(self._fails)))
            else:
                self._blocked.pop(next(iter(self._blocked)))


def client_host(request: Request) -> str:
    return request.client.host if request.client else "unknown"


# --- request bodies --------------------------------------------------------------------

class SubmitBody(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    idempotency_key: str = Field(pattern=r"^[A-Za-z0-9:_.-]{4,80}$")
    media_type: MediaType
    title: str = Field(min_length=1, max_length=200)
    year: int | None = None
    season: int | str | None = None  # 1, "s01", "S1", "season 1", "s01e05" (core.parse_season_episode)
    episode: int | str | None = None  # 5, "e05", "E5" (needs a season; only for tv)
    requester_name: str = Field(default="Owner (via Hermes)", max_length=64)


class ProposalBody(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: Literal["exception", "retry", "alternative", "cancel"]
    body: dict[str, Any] = Field(default_factory=dict)


class ExceptionProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    release_ref: str | None = Field(default=None, pattern=r"^[0-9a-f]{16}$")
    guid: str | None = Field(default=None, max_length=2000)
    reason: str = Field(min_length=1, max_length=500)


class SimpleProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    reason: str = Field(min_length=1, max_length=500)


# --- helpers -------------------------------------------------------------------------------

def release_ref(guid: str) -> str:
    """Opaque reference to a release; raw guids can embed indexer passkeys and are never exposed."""
    return hashlib.sha256(guid.encode()).hexdigest()[:16]


def release_entries(payload: Any, depth: int = 0) -> list[dict]:
    """All dicts carrying a `guid` inside an approval payload (top-level or nested lists/dicts)."""
    out: list[dict] = []
    if depth > 3:
        return out
    if isinstance(payload, dict):
        if isinstance(payload.get("guid"), str) and payload["guid"]:
            out.append(payload)
        for v in payload.values():
            if isinstance(v, (dict, list)):
                out.extend(release_entries(v, depth + 1))
    elif isinstance(payload, list):
        for v in payload[:50]:
            out.extend(release_entries(v, depth + 1))
    return out


def _scalar(v: Any, limit: int = 200) -> Any:
    if isinstance(v, str):
        return redact(v, limit=limit)
    if isinstance(v, (int, float, bool)) or v is None:
        return v
    if isinstance(v, (list, tuple)):
        return [_scalar(x, limit) for x in list(v)[:10]]
    if isinstance(v, dict):
        return {redact(str(k), limit=40): _scalar(x, limit) for k, x in list(v.items())[:15]}
    return redact(str(v), limit=limit)


def sanitized_release(entry: dict) -> dict:
    out = {"release_ref": release_ref(entry["guid"])}
    for k in RELEASE_FIELDS:
        if k != "guid" and k in entry:
            out[k] = _scalar(entry[k])
    return out


def _actor_label(actor: str) -> str:
    """Hide numeric user ids: owner:123 -> owner, discord:456 -> discord."""
    return actor.split(":", 1)[0] if actor else ""


def _submit_note(req: RequestRow) -> str:
    if req.state in (S.RESOLVING.value, S.SEARCHING.value):
        return "Searching. Nothing is downloaded until the owner approves a release in Telegram."
    if req.state in (S.AWAITING_APPROVAL.value, S.AWAITING_EXCEPTION.value):
        return "Pending owner approval via Telegram."
    return "Already processed; the owner decides through Telegram. See the request state."


def request_summary(req: RequestRow) -> dict:
    d = req.data
    return {
        "request_id": d["public_id"],
        "media_type": d["media_type"],
        "title": redact(d["canonical_title"] or d["title"], limit=120),
        "year": d["year"],
        "season": d["season"],
        "episode": d.get("episode"),
        "state": d["state"],
        "status": PUBLIC_LABEL[S(d["state"])],
        "progress": d["progress"],
        "updated_at": d["updated_at"],
    }


def request_detail(req: RequestRow) -> dict:
    d = req.data
    return {
        **request_summary(req),
        "requested_title": redact(d["title"], limit=120),
        "source": d["source"],
        "requester": redact(d["requester_name"], limit=64),
        "tmdb_id": d["tmdb_id"],
        "tvdb_id": d["tvdb_id"],
        "imdb_id": redact(d["imdb_id"], limit=20) or None,
        "eta_seconds": d["eta_seconds"],
        "error_code": redact(d["error_code"], limit=60) or None,
        "error_message": redact(d["error_message"], limit=300) or None,
        "retries": d["retries"],
        "subtitle_status": d["subtitle_status"],
        "release_title": redact(d["release_title"], limit=200) or None,
        "terminal": S(d["state"]) in TERMINAL_STATES,
        "created_at": d["created_at"],
    }


async def read_json(request: Request) -> dict:
    cl = request.headers.get("content-length")
    if cl is not None:
        try:
            if int(cl) > MAX_BODY_BYTES:
                raise ApiError(413, "body too large")
        except ValueError as e:
            raise ApiError(400, "bad content-length") from e
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > MAX_BODY_BYTES:
            raise ApiError(413, "body too large")
    try:
        data = json.loads(buf or b"null")
    except ValueError as e:
        raise ApiError(400, "invalid JSON") from e
    if not isinstance(data, dict):
        raise ApiError(400, "JSON object expected")
    return data


def _validation_error(e: ValidationError) -> ApiError:
    errs = [{"field": ".".join(str(x) for x in err["loc"]), "msg": redact(err["msg"], limit=120)}
            for err in e.errors()[:10]]
    return ApiError(422, "validation failed", details=errs)


# --- app factory -----------------------------------------------------------------------------

def create_app(core: Core, *, pipeline_hooks: Mapping[str, Callable[..., Awaitable[Any]]] | None = None,
               dashboard: DashboardContext | None = None) -> Starlette:
    hooks = dict(pipeline_hooks or {})
    settings = core.s
    repo = core.repo

    limiter = FailedAuthLimiter()

    def _token_ok(request: Request) -> None:
        host = client_host(request)
        if limiter.is_blocked(host):
            raise ApiError(429, "too many failed attempts; wait a minute")
        token = settings.api_token.get_secret_value()
        if not token:
            raise ApiError(403, "api disabled")
        auth = request.headers.get("authorization", "")
        scheme, _, provided = auth.partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(provided.strip().encode(), token.encode()):
            limiter.record_failure(host)
            raise ApiError(401, "unauthorized")

    def endpoint(fn: Callable[[Request], Awaitable[Any]], *, auth: bool = True) -> Callable:
        async def handler(request: Request) -> JSONResponse:
            try:
                if auth:
                    _token_ok(request)
                result = await fn(request)
            except ApiError as e:
                headers = {"WWW-Authenticate": "Bearer"} if e.status == 401 else None
                return JSONResponse({"error": e.error, **e.extra}, status_code=e.status, headers=headers)
            except ValidationError as e:
                err = _validation_error(e)
                return JSONResponse({"error": err.error, **err.extra}, status_code=err.status)
            except Exception:
                log.exception("API handler %s failed", fn.__name__)
                return JSONResponse({"error": "internal error"}, status_code=500)
            if isinstance(result, tuple):
                body, status = result
                return JSONResponse(body, status_code=status)
            return JSONResponse(result)

        handler.__name__ = fn.__name__
        return handler

    async def _req(request: Request) -> RequestRow:
        pid = request.path_params["public_id"]
        if not _PUBLIC_ID.match(pid):
            raise ApiError(404, "unknown request")
        req = await repo.get_by_public_id(pid)
        if req is None:
            raise ApiError(404, "unknown request")
        return req

    # --- read endpoints ------------------------------------------------------------------
    async def healthz(request: Request) -> dict:
        return {"status": "ok"}

    async def health(request: Request) -> dict:
        try:
            summary = core.availability.summary()
        except Exception:  # noqa: BLE001 - a broken component must not break /health
            summary = {}
        return {"availability": core.availability.state.value, "summary": _scalar(summary, 200),
                "dry_run": settings.dry_run}

    async def list_requests(request: Request) -> dict:
        rows = await repo.list_by_state(ACTIVE_STATES)
        return {"requests": [request_summary(r) for r in rows[-100:]], "count": len(rows)}

    async def get_request(request: Request) -> dict:
        return request_detail(await _req(request))

    async def diagnostics(request: Request) -> dict:
        req = await _req(request)
        cur = await repo.conn.execute(
            "SELECT at, actor, action FROM audit WHERE request_id=? ORDER BY id DESC LIMIT 20", (req.id,))
        audit = [{"at": r["at"], "actor": _actor_label(r["actor"]), "action": redact(r["action"], limit=80)}
                 for r in await cur.fetchall()]
        cur = await repo.conn.execute(
            "SELECT event_id, code, severity, delivery, created_at FROM events WHERE request_id=? "
            "ORDER BY id DESC LIMIT 10", (req.id,))
        events = [dict(r) for r in await cur.fetchall()]
        d = req.data
        out: dict[str, Any] = {
            "request_id": d["public_id"],
            "state": d["state"],
            "error": {"code": redact(d["error_code"], limit=60) or None,
                      "message": redact(d["error_message"], limit=300) or None},
            "progress": d["progress"],
            "eta_seconds": d["eta_seconds"],
            "last_progress_at": d["last_progress_at"],
            "retries": d["retries"],
            "release": {"title": redact(d["release_title"], limit=200) or None,
                        "release_ref": release_ref(d["release_guid"]) if d["release_guid"] else None,
                        "tracked": bool(d["download_id"])},
            "subtitle_status": d["subtitle_status"],
            "recent_audit": audit,
            "recent_events": events,
        }
        if (hook := hooks.get("diagnostics")) is not None:
            try:
                out["live"] = _scalar(await hook(req), 300)
            except Exception as e:  # noqa: BLE001 - hook failures are reported, never leaked
                out["live"] = {"error": type(e).__name__}
        return out

    async def releases(request: Request) -> dict:
        req = await _req(request)
        cur = await repo.conn.execute(
            "SELECT token, kind, status, proposed_by, payload, created_at, expires_at FROM approvals "
            "WHERE request_id=? AND kind IN (?,?) ORDER BY id DESC LIMIT 10",
            (req.id, ApprovalKind.EXCEPTION.value, ApprovalKind.ALTERNATIVE.value))
        proposals = []
        for r in await cur.fetchall():
            try:
                payload = json.loads(r["payload"])
            except ValueError:
                payload = {}
            proposals.append({
                "proposal_id": r["token"], "kind": r["kind"], "status": r["status"],
                "proposed_by": _actor_label(r["proposed_by"]), "created_at": r["created_at"],
                "releases": [sanitized_release(e) for e in release_entries(payload)][:20],
                "reason": redact(payload.get("reason"), limit=300) or None if isinstance(payload, dict) else None,
            })
        return {"request_id": req.public_id, "state": req.state, "proposals": proposals}

    async def subtitles(request: Request) -> dict:
        req = await _req(request)
        return {"request_id": req.public_id, "state": req.state, "subtitle_status": req.subtitle_status}

    # --- write endpoints -----------------------------------------------------------------
    async def submit(request: Request) -> tuple[dict, int]:
        body = SubmitBody.model_validate(await read_json(request))
        key = f"hermes:{body.idempotency_key}"
        # Idempotent replay: return the existing request without touching quota or approvals.
        cur = await repo.conn.execute("SELECT id FROM requests WHERE idempotency_key=?", (key,))
        existing = await cur.fetchone()
        if existing is not None:
            prior = await repo.get(existing["id"])
            assert prior is not None
            return {"ok": True, "message": "already submitted", "request": request_summary(prior),
                    "note": _submit_note(prior)}, 200
        active = await repo.list_active_for(RequestSource.HERMES, HERMES_REQUESTER_ID)
        if len(active) >= settings.user_active_request_limit:
            raise ApiError(429, "too many active Hermes-submitted requests")
        cur = await repo.conn.execute(
            "SELECT COUNT(*) AS n FROM audit WHERE actor=? AND action='request.create' AND at>?",
            (f"{RequestSource.HERMES.value}:{HERMES_REQUESTER_ID}", time.time() - 3600))
        if int((await cur.fetchone())["n"]) >= MAX_HERMES_SUBMITS_PER_HOUR:
            raise ApiError(429, "too many submissions in the last hour; wait for the owner")
        res = await core.submit_request(
            source=RequestSource.HERMES, idempotency_key=key,
            requester_id=HERMES_REQUESTER_ID, requester_name=clean_user_text(body.requester_name, limit=64),
            media_type=body.media_type, title=body.title, year=body.year, season=body.season,
            episode=body.episode, enforce_availability=True,
        )
        if res.ok and res.request is not None:
            return {"ok": True, "message": res.message, "request": request_summary(res.request),
                    "note": _submit_note(res.request)}, 201
        if res.message == OFFLINE_MESSAGE:
            raise ApiError(503, "offline", message=res.message)
        if res.request is not None:
            raise ApiError(409, "duplicate", message=res.message, request=request_summary(res.request))
        raise ApiError(400, "rejected", message=res.message)

    async def _hourly_hermes_proposals(req: RequestRow) -> int:
        cur = await repo.conn.execute(
            "SELECT COUNT(*) AS n FROM approvals WHERE request_id=? AND proposed_by=? AND created_at>?",
            (req.id, HERMES_ACTOR, time.time() - 3600))
        row = await cur.fetchone()
        return int(row["n"])

    async def _system_release(req: RequestRow, p: ExceptionProposal) -> dict:
        """A release Jellykeeperr currently offers: a system exception approval that is still PENDING and unexpired.

        Superseded, expired, decided or otherwise withdrawn system proposals are refused with 409 (F-20).
        """
        if (p.release_ref is None) == (p.guid is None):
            raise ApiError(422, "exactly one of release_ref or guid is required")
        cur = await repo.conn.execute(
            "SELECT payload, status, expires_at FROM approvals WHERE request_id=? AND kind=? AND proposed_by=? "
            "ORDER BY id DESC LIMIT 50",
            (req.id, ApprovalKind.EXCEPTION.value, "system"))
        now = time.time()
        withdrawn = False
        for r in await cur.fetchall():
            try:
                payload = json.loads(r["payload"])
            except ValueError:
                continue
            for entry in release_entries(payload):
                if (p.guid is not None and hmac.compare_digest(entry["guid"].encode(), p.guid.encode())) or \
                        (p.release_ref is not None and release_ref(entry["guid"]) == p.release_ref):
                    if r["status"] == ApprovalStatus.PENDING.value and r["expires_at"] > now:
                        return entry
                    withdrawn = True
        if withdrawn:
            raise ApiError(409, "release no longer offered")
        raise ApiError(422, "unknown release: exceptions may only reference releases Jellykeeperr proposed")

    async def propose(request: Request) -> tuple[dict, int]:
        req = await _req(request)
        pb = ProposalBody.model_validate(await read_json(request))
        state = S(req.state)
        if state not in PROPOSABLE[pb.kind]:
            raise ApiError(409, f"'{pb.kind}' cannot be proposed while the request is {state.value}")
        if await _hourly_hermes_proposals(req) >= MAX_HERMES_PROPOSALS_PER_HOUR:
            raise ApiError(429, "too many proposals for this request; wait for the owner")
        if pb.kind == "exception":
            ep = ExceptionProposal.model_validate(pb.body)
            entry = await _system_release(req, ep)
            # Same shape as the system's own exception payloads: the approved release is read from `release`.
            body = {"release": {k: v for k, v in entry.items() if k != "violations"},
                    "violations": [{"rule": "owner_proposal", "detail": redact(ep.reason, limit=500)}]}
            body["reason"] = redact(ep.reason, limit=500)
            body["proposed_by_hermes_reason"] = redact(ep.reason, limit=500)
            kind = ApprovalKind.EXCEPTION
        else:
            sp = SimpleProposal.model_validate(pb.body)
            body = {"action": pb.kind, "state": state.value, "reason": redact(sp.reason, limit=500)}
            kind = ApprovalKind(pb.kind)
        # Exception proposals are sibling options: never supersede the system's pending near misses.
        supersede = kind is not ApprovalKind.EXCEPTION
        token = await core.propose(req, kind, body, proposed_by=HERMES_ACTOR, supersede=supersede)
        return {"proposal_id": token, "kind": kind.value, "status": "pending_owner_approval",
                "note": "Only the owner can approve, using Jellykeeperr's Telegram buttons."}, 201

    async def event_response(request: Request) -> dict:
        eid = request.path_params["event_id"]
        if not _EVENT_ID.match(eid):
            raise ApiError(404, "unknown event")
        resp = HermesResponse.model_validate(await read_json(request))
        if resp.event_id != eid:
            raise ApiError(422, "event_id in body does not match the URL")
        try:
            event = await validate_for_event(resp, repo)
        except ResponseRejected as e:
            raise ApiError(e.status, e.reason) from e
        stored = resp.model_dump()
        # Compare-and-set: two concurrent responses for the same event cannot both succeed.
        won = await repo.mark_event_answered(eid, stored)
        if not won:
            raise ApiError(409, "event already answered")
        await repo.audit(HERMES_ACTOR, "event.response", event["request_id"],
                         {"event_id": eid, "suggested_action": resp.suggested_action, "confidence": resp.confidence})
        asked = False
        if resp.owner_question and core.owner is not None:
            req = await repo.get(event["request_id"]) if event["request_id"] is not None else None
            try:
                await core.owner.send_alert("Hermes: " + redact(resp.owner_question, limit=500), request=req)
                asked = True
            except Exception:
                log.exception("failed to forward Hermes question for %s", eid)
        return {"ok": True, "event_id": eid, "owner_question_forwarded": asked}

    async def seerr_webhook(request: Request) -> tuple[dict, int]:
        if not settings.api_token.get_secret_value():
            raise ApiError(403, "api disabled")  # empty API token: only /healthz is served
        if not settings.seerr_enabled:
            raise ApiError(501, "seerr integration disabled")
        host = client_host(request)
        if limiter.is_blocked(host):
            raise ApiError(429, "too many failed attempts; wait a minute")
        secret = settings.seerr_webhook_secret.get_secret_value()
        provided = request.headers.get("authorization", "")
        if not secret or not hmac.compare_digest(provided.encode(), secret.encode()):
            limiter.record_failure(host)
            raise ApiError(401, "unauthorized")
        payload = await read_json(request)
        hook = hooks.get("seerr_webhook")
        if hook is None:
            raise ApiError(501, "seerr ingest not implemented yet (phase 3)")
        return _scalar(await hook(payload), 200), 202

    p = "/api/v1"
    routes = [
        Route("/healthz", endpoint(healthz, auth=False), methods=["GET"]),
        Route(f"{p}/healthz", endpoint(healthz, auth=False), methods=["GET"]),
        Route(f"{p}/health", endpoint(health), methods=["GET"]),
        Route(f"{p}/requests", endpoint(list_requests), methods=["GET"]),
        Route(f"{p}/requests", endpoint(submit), methods=["POST"]),
        Route(f"{p}/requests/{{public_id}}", endpoint(get_request), methods=["GET"]),
        Route(f"{p}/requests/{{public_id}}/diagnostics", endpoint(diagnostics), methods=["GET"]),
        Route(f"{p}/requests/{{public_id}}/releases", endpoint(releases), methods=["GET"]),
        Route(f"{p}/requests/{{public_id}}/subtitles", endpoint(subtitles), methods=["GET"]),
        Route(f"{p}/requests/{{public_id}}/proposals", endpoint(propose), methods=["POST"]),
        Route(f"{p}/events/{{event_id}}/response", endpoint(event_response), methods=["POST"]),
        Route(f"{p}/seerr/webhook", endpoint(seerr_webhook, auth=False), methods=["POST"]),
    ]
    if dashboard is not None:
        from ..dashboard.routes import build_routes

        routes.extend(build_routes(dashboard))  # owner dashboard (/ui) and /metrics
    return Starlette(routes=routes)
