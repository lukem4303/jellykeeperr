"""Private API: auth, route surface, body cap, submit, proposals, Hermes event responses."""

from __future__ import annotations

import json
import uuid

import httpx
import pytest

from jellybot import approvals, db
from jellybot.api.app import create_app, release_ref
from jellybot.config import Settings
from jellybot.core import OFFLINE_MESSAGE, Core
from jellybot.dispatcher.events import emit
from jellybot.models import (
    ApprovalKind,
    Availability,
    EventCode,
    EventDelivery,
    MediaType,
    RequestSource,
    Severity,
)
from jellybot.models import (
    RequestState as S,
)

TOKEN = "api-token-0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
GB = 1024**3
GUID_A = "https://indexer.example/dl/a?apikey=PASSKEY-AAAA"
GUID_B = "https://indexer.example/dl/b?apikey=PASSKEY-BBBB"


def build_settings(tmp_path, **kw) -> Settings:
    base = dict(  # noqa: C408
        _env_file=None, data_dir=str(tmp_path), db_path=str(tmp_path / "api.sqlite3"),
        api_token=TOKEN, telegram_owner_user_id=111, telegram_owner_chat_id=111,
        user_active_request_limit=50,
    )
    base.update(kw)
    return Settings(**base)


class FakeAvail:
    def __init__(self, st=Availability.ONLINE):
        self.state = st

    def summary(self):
        return {"model": "example-model-7b"}


class FakeOwner:
    def __init__(self):
        self.alerts: list[str] = []

    async def send_approval_card(self, req, kind, token, body):
        return 99

    async def send_alert(self, text, *, request=None):
        self.alerts.append(text)


class Env:
    def __init__(self, settings, repo, core, avail, client):
        self.settings = settings
        self.repo = repo
        self.core = core
        self.avail = avail
        self.client = client


@pytest.fixture
async def make_env(tmp_path):
    conns = []
    clients = []

    async def _make(**kw) -> Env:
        s = build_settings(tmp_path, **kw)
        conn = await db.connect(s.db_path)
        conns.append(conn)
        repo = db.Repo(conn)
        avail = FakeAvail()
        core = Core(s, repo, avail)
        core.set_callback_secret(b"k" * 32)
        core.owner = FakeOwner()
        app = create_app(core)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api.test")
        clients.append(client)
        return Env(s, repo, core, avail, client)

    yield _make
    for c in clients:
        await c.aclose()
    for conn in conns:
        await conn.close()


async def new_request(repo: db.Repo, path=(S.SEARCHING, S.AWAITING_EXCEPTION)):
    req = await repo.create(
        source=RequestSource.DISCORD, idempotency_key=f"d:{uuid.uuid4().hex[:10]}", requester_id="12345",
        requester_name="Alice", media_type=MediaType.MOVIE, title=f"Charade {uuid.uuid4().hex[:6]}", year=1963,
        season=None,
    )
    for st in path:
        req = await repo.transition(req.id, st, actor="system")
    return req


async def walk(repo: db.Repo, req, states):
    for st in states:
        req = await repo.transition(req.id, st, actor="system")
    return req


def heat_release(guid: str, indexer_id: int = 3) -> dict:
    return {"guid": guid, "indexer_id": indexer_id, "title": "Charade.1963.1080p.WEB-DL.x265",
            "size_bytes": 6 * GB, "seeders": 140, "resolution": 1080, "codec": "hevc", "source": "webdl",
            "violations": [{"rule": "max_size", "detail": "6.0 GiB > 5 GiB"}]}


async def pending_exception_count(repo: db.Repo, request_id: int) -> int:
    cur = await repo.conn.execute(
        "SELECT COUNT(*) AS n FROM approvals WHERE request_id=? AND kind=? AND status='pending'",
        (request_id, ApprovalKind.EXCEPTION.value))
    return int((await cur.fetchone())["n"])


# --- auth and surface ----------------------------------------------------------------------

async def test_healthz_is_open_without_token(make_env):
    env = await make_env()
    r = await env.client.get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


async def test_missing_or_wrong_token_is_401(make_env):
    env = await make_env()
    assert (await env.client.get("/api/v1/health")).status_code == 401
    assert (await env.client.get("/api/v1/health", headers={"Authorization": "Bearer nope"})).status_code == 401
    assert (await env.client.get("/api/v1/health", headers={"Authorization": f"Basic {TOKEN}"})).status_code == 401
    assert (await env.client.get("/api/v1/health", headers={"Authorization": "Bearer "})).status_code == 401
    assert (await env.client.get("/api/v1/health", headers=AUTH)).status_code == 200


async def test_empty_token_serves_only_healthz(make_env):
    env = await make_env(api_token="")
    assert (await env.client.get("/healthz")).status_code == 200
    assert (await env.client.get("/api/v1/health", headers=AUTH)).status_code == 403
    assert (await env.client.get("/api/v1/requests", headers=AUTH)).status_code == 403
    assert (await env.client.post("/api/v1/requests", headers=AUTH, json={})).status_code == 403
    assert (await env.client.post("/api/v1/seerr/webhook", json={})).status_code == 403


async def test_no_approval_grab_delete_or_settings_routes(make_env):
    env = await make_env()
    app_paths = [getattr(r, "path", "") for r in create_app(env.core).routes]
    assert not [p for p in app_paths if any(w in p for w in ("approve", "reject", "grab", "delete", "setting"))]
    attempts = [
        ("POST", "/api/v1/requests/R1/approve"),
        ("POST", "/api/v1/requests/R1/reject"),
        ("POST", "/api/v1/requests/R1/grab"),
        ("POST", "/api/v1/approvals/abc"),
        ("POST", "/api/v1/approvals/abc/approve"),
        ("DELETE", "/api/v1/requests/R1"),
        ("POST", "/api/v1/settings"),
    ]
    for method, path in attempts:
        r = await env.client.request(method, path, headers=AUTH, json={})
        assert r.status_code in (404, 405), (method, path, r.status_code)


async def test_read_endpoints_hide_requester_ids(make_env):
    env = await make_env()
    req = await new_request(env.repo)
    detail = await env.client.get(f"/api/v1/requests/{req.public_id}", headers=AUTH)
    assert detail.status_code == 200
    body = detail.json()
    assert body["request_id"] == req.public_id and body["requester"] == "Alice"
    assert "12345" not in detail.text
    assert (await env.client.get(f"/api/v1/requests/{req.public_id}/diagnostics", headers=AUTH)).status_code == 200
    assert (await env.client.get(f"/api/v1/requests/{req.public_id}/releases", headers=AUTH)).status_code == 200
    assert (await env.client.get(f"/api/v1/requests/{req.public_id}/subtitles", headers=AUTH)).status_code == 200
    listing = await env.client.get("/api/v1/requests", headers=AUTH)
    assert listing.status_code == 200 and listing.json()["count"] == 1
    assert "12345" not in listing.text
    assert (await env.client.get("/api/v1/requests/R99999", headers=AUTH)).status_code == 404
    assert (await env.client.get("/api/v1/requests/junk", headers=AUTH)).status_code == 404
    health = await env.client.get("/api/v1/health", headers=AUTH)
    assert health.json()["availability"] == "online"


async def test_body_cap_returns_413(make_env):
    env = await make_env()
    big = {"idempotency_key": "abcd1234", "media_type": "movie", "title": "x" * (65 * 1024)}
    r = await env.client.post("/api/v1/requests", headers=AUTH, content=json.dumps(big))
    assert r.status_code == 413


# --- submit ----------------------------------------------------------------------------------

def submit_body(key="hermes-test-1", title="Nosferatu", **kw):
    return {"idempotency_key": key, "media_type": "movie", "title": title, "year": 1922, **kw}


async def test_submit_is_pending_approval_and_replay_is_idempotent(make_env):
    env = await make_env()
    r = await env.client.post("/api/v1/requests", headers=AUTH, json=submit_body())
    assert r.status_code == 201
    data = r.json()
    assert data["request"]["state"] == S.RESOLVING.value
    assert "Searching" in data["note"]
    rid = data["request"]["request_id"]
    replay = await env.client.post("/api/v1/requests", headers=AUTH, json=submit_body())
    assert replay.status_code == 200 and replay.json()["request"]["request_id"] == rid
    assert replay.json()["note"].startswith("Searching")
    cur = await env.repo.conn.execute("SELECT COUNT(*) AS n FROM approvals WHERE kind=?",
                                      (ApprovalKind.REQUEST.value,))
    assert (await cur.fetchone())["n"] == 0  # no owner card at submit; the search proposes it


async def test_submit_while_offline_is_503(make_env):
    env = await make_env(ai_required_for_requests=True)
    env.avail.state = Availability.OFFLINE
    r = await env.client.post("/api/v1/requests", headers=AUTH, json=submit_body())
    assert r.status_code == 503 and r.json()["message"] == OFFLINE_MESSAGE


async def test_submit_validation(make_env):
    env = await make_env()
    assert (await env.client.post("/api/v1/requests", headers=AUTH, json=submit_body(extra=1))).status_code == 422
    tv_no_season = {"idempotency_key": "tv-key-1", "media_type": "tv", "title": "Flash Gordon"}
    assert (await env.client.post("/api/v1/requests", headers=AUTH, json=tv_no_season)).status_code == 400
    assert (await env.client.post("/api/v1/requests", headers=AUTH,
                                  json=submit_body(key="bad key!"))).status_code == 422
    assert (await env.client.post("/api/v1/requests", headers=AUTH,
                                  json=submit_body(year=1500, key="year-key"))).status_code == 400


async def test_submit_rate_limit_is_ten_per_rolling_hour(make_env):
    env = await make_env()
    for i in range(10):
        r = await env.client.post("/api/v1/requests", headers=AUTH, json=submit_body(key=f"hermes-k-{i:02d}",
                                                                                       title=f"Film {i}"))
        assert r.status_code == 201, (i, r.text)
    r = await env.client.post("/api/v1/requests", headers=AUTH, json=submit_body(key="hermes-k-11",
                                                                               title="Film 11"))
    assert r.status_code == 429


# --- proposals --------------------------------------------------------------------------------

async def test_invented_exception_guid_is_rejected(make_env):
    env = await make_env()
    req = await new_request(env.repo)
    r = await env.client.post(f"/api/v1/requests/{req.public_id}/proposals", headers=AUTH,
                              json={"kind": "exception", "body": {"release_ref": "0123456789abcdef",
                                                                  "reason": "looks good"}})
    assert r.status_code == 422
    r = await env.client.post(f"/api/v1/requests/{req.public_id}/proposals", headers=AUTH,
                              json={"kind": "exception", "body": {"guid": "https://evil/x", "reason": "x"}})
    assert r.status_code == 422


async def test_hermes_exception_keeps_system_sibling_options_pending(make_env):
    env = await make_env()
    req = await new_request(env.repo)
    # two system near misses (non-superseding, as the pipeline creates sibling options)
    await env.core.propose(req, ApprovalKind.EXCEPTION, heat_release(GUID_A, 3), proposed_by="system",
                           supersede=False)
    await env.core.propose(req, ApprovalKind.EXCEPTION, heat_release(GUID_B, 4), proposed_by="system",
                           supersede=False)
    assert await pending_exception_count(env.repo, req.id) == 2

    r = await env.client.post(f"/api/v1/requests/{req.public_id}/proposals", headers=AUTH,
                              json={"kind": "exception", "body": {"release_ref": release_ref(GUID_A),
                                                                  "reason": "only 20% over the cap"}})
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "pending_owner_approval"
    assert await pending_exception_count(env.repo, req.id) == 3  # system options were not superseded

    appr = await env.repo.get_approval(r.json()["proposal_id"])
    payload = json.loads(appr["payload"])
    assert payload["release"]["guid"] == GUID_A and payload["release"]["indexer_id"] == 3  # what gets grabbed
    assert payload["proposed_by_hermes_reason"] == "only 20% over the cap"
    assert appr["proposed_by"] == "hermes"

    releases = await env.client.get(f"/api/v1/requests/{req.public_id}/releases", headers=AUTH)
    assert releases.status_code == 200
    assert "PASSKEY" not in releases.text  # opaque release_ref, never the raw guid
    assert release_ref(GUID_A) in releases.text


async def test_proposal_state_matrix_matches_the_state_machine(make_env):
    env = await make_env()
    cases = [
        ("retry", (S.FAILED,), 201),
        ("retry", (S.SEARCHING, S.AWAITING_EXCEPTION), 409),
        ("alternative", (S.SEARCHING, S.AWAITING_APPROVAL, S.GRABBING, S.QUEUED, S.STALLED), 201),
        ("alternative", (S.SEARCHING, S.AWAITING_APPROVAL, S.GRABBING, S.QUEUED, S.DOWNLOADING), 201),
        ("alternative", (S.SEARCHING, S.AWAITING_APPROVAL, S.GRABBING, S.QUEUED, S.DOWNLOADING, S.IMPORTING), 409),
        ("alternative", (S.SEARCHING, S.AWAITING_EXCEPTION), 201),
        ("cancel", (S.SEARCHING, S.AWAITING_APPROVAL, S.GRABBING, S.QUEUED, S.IMPORTING, S.AVAILABLE), 409),
        ("cancel", (S.SEARCHING, S.AWAITING_APPROVAL, S.GRABBING, S.QUEUED), 201),
    ]
    for kind, path, expected in cases:
        req = await walk(env.repo, await new_request(env.repo, path=()), path)
        r = await env.client.post(f"/api/v1/requests/{req.public_id}/proposals", headers=AUTH,
                                  json={"kind": kind, "body": {"reason": "owner wants this"}})
        assert r.status_code == expected, (kind, path, r.status_code, r.text)


async def test_proposal_body_must_be_an_object_and_reason_required(make_env):
    env = await make_env()
    req = await walk(env.repo, await new_request(env.repo, path=()), (S.FAILED,))
    r = await env.client.post(f"/api/v1/requests/{req.public_id}/proposals", headers=AUTH,
                              json={"kind": "retry", "body": {}})
    assert r.status_code == 422
    r = await env.client.post(f"/api/v1/requests/{req.public_id}/proposals", headers=AUTH,
                              json={"kind": "approve", "body": {"reason": "x"}})
    assert r.status_code == 422


# --- event responses --------------------------------------------------------------------------

async def dispatched_event(env: Env):
    req = await new_request(env.repo)
    eid = await emit(env.repo, code=EventCode.NO_QUALIFYING_RELEASE, severity=Severity.WARNING, request=req,
                     diagnostics={"note": "near miss"}, task="explain", cooldown_s=1800)
    await env.repo.set_event_delivery(eid, EventDelivery.DISPATCHED)
    return req, eid


def response_for(eid: str, rid: str | None, action="approve_exception", **kw) -> dict:
    d = {"event_id": eid, "request_id": rid, "summary": "Only 20% over the size cap.",
         "diagnosis": "The best near miss is a well-seeded 1080p HEVC release.", "confidence": "high",
         "suggested_action": action, "owner_question": None, "proposal_id": None}
    d.update(kw)
    return d


async def test_event_response_with_wrong_request_id_is_rejected(make_env):
    env = await make_env()
    _req, eid = await dispatched_event(env)
    r = await env.client.post(f"/api/v1/events/{eid}/response", headers=AUTH,
                              json=response_for(eid, "R99999"))
    assert 400 <= r.status_code < 500
    r = await env.client.post(f"/api/v1/events/{eid}/response", headers=AUTH,
                              json=response_for(eid, None))
    assert 400 <= r.status_code < 500
    assert (await env.repo.get_event(eid))["delivery"] == EventDelivery.DISPATCHED.value


async def test_event_response_validation_and_binding(make_env):
    env = await make_env()
    req, eid = await dispatched_event(env)
    ok_rid = req.public_id
    # body event_id must match the URL
    other = "E" + "f" * 12
    r = await env.client.post(f"/api/v1/events/{eid}/response", headers=AUTH,
                              json=response_for(other, ok_rid))
    assert r.status_code == 422
    # not a permitted action for this event type
    r = await env.client.post(f"/api/v1/events/{eid}/response", headers=AUTH,
                              json=response_for(eid, ok_rid, action="choose_identity"))
    assert r.status_code == 422
    # unknown fields are rejected
    r = await env.client.post(f"/api/v1/events/{eid}/response", headers=AUTH,
                              json={**response_for(eid, ok_rid), "approve": True})
    assert r.status_code == 422
    # unknown event
    r = await env.client.post("/api/v1/events/E000000000000/response", headers=AUTH,
                              json=response_for("E000000000000", ok_rid))
    assert r.status_code == 404
    assert (await env.repo.get_event(eid))["delivery"] == EventDelivery.DISPATCHED.value


async def test_valid_event_response_is_stored_answered_once(make_env):
    env = await make_env()
    req, eid = await dispatched_event(env)
    r = await env.client.post(f"/api/v1/events/{eid}/response", headers=AUTH,
                              json=response_for(eid, req.public_id, owner_question="Want me to approve it?"))
    assert r.status_code == 200 and r.json()["ok"] is True
    event = await env.repo.get_event(eid)
    assert event["delivery"] == EventDelivery.ANSWERED.value
    assert json.loads(event["response"])["suggested_action"] == "approve_exception"
    assert env.core.owner.alerts and env.core.owner.alerts[0].startswith("Hermes: Want me")
    again = await env.client.post(f"/api/v1/events/{eid}/response", headers=AUTH,
                                  json=response_for(eid, req.public_id))
    assert again.status_code == 409


async def test_response_for_dropped_event_is_refused(make_env):
    env = await make_env()
    req, eid = await dispatched_event(env)
    await env.repo.set_event_delivery(eid, EventDelivery.DROPPED)
    r = await env.client.post(f"/api/v1/events/{eid}/response", headers=AUTH,
                              json=response_for(eid, req.public_id))
    assert r.status_code == 409


async def test_hermes_proposal_reference_must_be_a_hermes_proposal_for_the_request(make_env):
    env = await make_env()
    req, eid = await dispatched_event(env)
    r = await env.client.post(f"/api/v1/events/{eid}/response", headers=AUTH,
                              json=response_for(eid, req.public_id, proposal_id="0123456789abcdef"))
    assert r.status_code == 422


# --- F-20: only the release Jellykeeperr currently offers can be re-proposed -----------------------

async def test_superseded_system_release_is_no_longer_offered(make_env):
    env = await make_env()
    req = await new_request(env.repo)
    await env.core.propose(req, ApprovalKind.EXCEPTION, heat_release(GUID_A, 3), proposed_by="system")
    # a newer near miss supersedes the first system proposal (default supersede=True)
    await env.core.propose(req, ApprovalKind.EXCEPTION, heat_release(GUID_B, 4), proposed_by="system")
    url = f"/api/v1/requests/{req.public_id}/proposals"

    stale = await env.client.post(url, headers=AUTH, json={"kind": "exception", "body": {
        "release_ref": release_ref(GUID_A), "reason": "revive it"}})
    assert stale.status_code == 409
    assert stale.json()["error"] == "release no longer offered"

    current = await env.client.post(url, headers=AUTH, json={"kind": "exception", "body": {
        "release_ref": release_ref(GUID_B), "reason": "current one"}})
    assert current.status_code == 201


async def test_expired_but_still_pending_system_release_is_no_longer_offered(make_env):
    env = await make_env()
    req = await new_request(env.repo)
    body = {**heat_release(GUID_A, 3), "request_id": req.public_id, "kind": "exception"}
    await env.repo.create_approval(req.id, ApprovalKind.EXCEPTION, body, approvals.payload_hash(body),
                                   proposed_by="system", ttl_s=-60)  # status still 'pending', but past expiry
    r = await env.client.post(f"/api/v1/requests/{req.public_id}/proposals", headers=AUTH, json={
        "kind": "exception", "body": {"guid": GUID_A, "reason": "stale card"}})
    assert r.status_code == 409 and r.json()["error"] == "release no longer offered"


async def test_exception_never_offered_by_the_system_is_unknown_not_withdrawn(make_env):
    env = await make_env()
    req = await new_request(env.repo)
    r = await env.client.post(f"/api/v1/requests/{req.public_id}/proposals", headers=AUTH, json={
        "kind": "exception", "body": {"guid": GUID_A, "reason": "first"}})
    assert r.status_code == 422  # never offered by the system: unknown, not 'no longer offered'


# --- F-12: failed-auth throttle ----------------------------------------------------------------

async def test_ten_failed_bearer_attempts_block_the_host_for_a_minute(make_env):
    env = await make_env()
    for _ in range(10):
        assert (await env.client.get("/api/v1/health", headers={"Authorization": "Bearer guess"})).status_code == 401
    blocked = await env.client.get("/api/v1/health", headers=AUTH)  # even the right token is refused now
    assert blocked.status_code == 429
    assert blocked.json()["error"].startswith("too many failed attempts")
    assert (await env.client.get("/healthz")).status_code == 200  # unauthenticated liveness stays open


async def test_successful_requests_below_the_limit_are_not_throttled(make_env):
    env = await make_env()
    for _ in range(9):
        assert (await env.client.get("/api/v1/health", headers={"Authorization": "Bearer nope"})).status_code == 401
    assert (await env.client.get("/api/v1/health", headers=AUTH)).status_code == 200
