"""HealthMonitor: LM Studio + Hermes + injected media checks, hysteresis, read-only calls."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import httpx
import pytest
import respx
from pydantic import SecretStr

from jellybot import db
from jellybot.config import Settings
from jellybot.core import Core
from jellybot.models import Availability, EventCode
from jellybot.workers.health import HealthMonitor

LM = "http://lm.test:1234"
HEALTH = "http://hermes.test/health"
MODEL = "example-model-7b"
ONLINE, OFFLINE, DEGRADED = Availability.ONLINE, Availability.OFFLINE, Availability.DEGRADED


def build_settings(tmp_path, **kw) -> Settings:
    base = dict(  # noqa: C408
        _env_file=None, data_dir=str(tmp_path), db_path=str(tmp_path / "h.sqlite3"),
        lmstudio_url=LM, lmstudio_model_id=MODEL, hermes_health_url=HEALTH,
        hermes_webhook_url="http://hermes.test/webhooks/jellybot", hermes_webhook_secret="x" * 24,
        health_poll_interval_s=1, max_retries=3, http_timeout_s=2.0,
    )
    base.update(kw)
    return Settings(**base)


class World:
    """Mutable fake state of LM Studio and Hermes."""

    def __init__(self, *, loaded=True, present=True, hermes="ok", v1_status=200, v0_state="loaded"):
        self.loaded = loaded
        self.present = present
        self.hermes = hermes  # ok | down | bad
        self.v1_status = v1_status
        self.v0_state = v0_state


def mount(router: respx.MockRouter, w: World) -> None:
    def v1(request: httpx.Request) -> httpx.Response:
        if w.v1_status != 200:
            return httpx.Response(w.v1_status, json={})
        if not w.present:
            models = [{"key": "some-other-model", "loaded_instances": []}]
        else:
            models = [{"key": MODEL, "loaded_instances": [{"id": "i1"}] if w.loaded else []}]
        return httpx.Response(200, json={"models": models})

    def v0(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"id": MODEL, "state": w.v0_state}]})

    def hermes(request: httpx.Request) -> httpx.Response:
        if w.hermes == "down":
            raise httpx.ConnectError("connection refused", request=request)
        if w.hermes == "bad":
            return httpx.Response(200, json={"status": "starting", "platform": "webhook"})
        return httpx.Response(200, json={"status": "ok", "platform": "webhook"})

    router.get(f"{LM}/api/v1/models").mock(side_effect=v1)
    router.get(f"{LM}/api/v0/models").mock(side_effect=v0)
    router.get(HEALTH).mock(side_effect=hermes)


@asynccontextmanager
async def harness(settings: Settings, w: World, media=None, clock=None):
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        mount(router, w)
        mon = HealthMonitor(settings, media_checks=media, **({"clock": clock} if clock else {}))
        try:
            yield mon, router
        finally:
            await mon.aclose()


class Toggle:
    """Injected media health check."""

    def __init__(self, ok=True, raises=False):
        self.ok = ok
        self.raises = raises

    async def __call__(self) -> bool:
        if self.raises:
            raise RuntimeError("boom")
        return self.ok


# --- LM Studio model presence ----------------------------------------------------------

async def test_loaded_model_and_hermes_ok_is_online(tmp_path):
    s = build_settings(tmp_path)
    async with harness(s, World()) as (mon, router):
        assert mon.state is OFFLINE  # initial state until the first check completes
        assert not mon.summary()["checked"]
        assert await mon.check_once() is ONLINE
        assert mon.state is ONLINE
        # read-only: only model listings and the Hermes health route are ever touched
        assert {(c.request.method, c.request.url.path) for c in router.calls} == {
            ("GET", "/api/v1/models"), ("GET", "/health")}


async def test_not_loaded_model_is_offline(tmp_path):
    s = build_settings(tmp_path)
    async with harness(s, World(loaded=False)) as (mon, _):
        assert await mon.check_once() is OFFLINE
        assert await mon.check_once() is OFFLINE


async def test_offline_needs_two_consecutive_failures_and_one_success_recovers(tmp_path):
    s = build_settings(tmp_path)
    w = World()
    async with harness(s, w) as (mon, _):
        assert await mon.check_once() is ONLINE
        w.loaded = False
        assert await mon.check_once() is ONLINE  # one failure: hysteresis keeps it online
        assert await mon.check_once() is OFFLINE  # second consecutive failure
        w.loaded = True
        assert await mon.check_once() is ONLINE  # one success recovers


async def test_require_model_loaded_false_accepts_present_model(tmp_path):
    s = build_settings(tmp_path, require_model_loaded=False)
    w = World(loaded=False)
    async with harness(s, w) as (mon, _):
        assert await mon.check_once() is ONLINE
    w2 = World(loaded=False, present=False)
    async with harness(s, w2) as (mon, _):
        assert await mon.check_once() is OFFLINE  # not even present


async def test_v0_fallback_when_v1_is_unavailable(tmp_path):
    s = build_settings(tmp_path)
    w = World(v1_status=404, v0_state="loaded")
    async with harness(s, w) as (mon, router):
        assert await mon.check_once() is ONLINE
        assert any(c.request.url.path == "/api/v0/models" for c in router.calls)
    w = World(v1_status=404, v0_state="not-loaded")
    async with harness(s, w) as (mon, _):
        assert await mon.check_once() is OFFLINE


# --- Hermes -------------------------------------------------------------------------------

async def test_hermes_down_is_offline_after_two_failures(tmp_path):
    s = build_settings(tmp_path)
    w = World()
    async with harness(s, w) as (mon, _):
        assert await mon.check_once() is ONLINE
        w.hermes = "down"
        assert await mon.check_once() is ONLINE
        assert await mon.check_once() is OFFLINE
        assert mon.summary()["components"]["hermes"]["reachable"] is False


async def test_hermes_status_not_ok_is_offline(tmp_path):
    s = build_settings(tmp_path)
    async with harness(s, World(hermes="bad")) as (mon, _):
        assert await mon.check_once() is OFFLINE
        assert await mon.check_once() is OFFLINE


# --- media checks ------------------------------------------------------------------------

async def test_media_check_down_is_degraded_not_offline(tmp_path):
    s = build_settings(tmp_path)
    radarr = Toggle(ok=False)
    async with harness(s, World(), media={"radarr": radarr}) as (mon, _):
        assert await mon.check_once() is DEGRADED  # AI is up, a media service is down
        radarr.ok = True
        assert await mon.check_once() is ONLINE
        radarr.ok = False
        assert await mon.check_once() is ONLINE  # hysteresis: one failure
        assert await mon.check_once() is DEGRADED


async def test_media_check_exception_is_degraded(tmp_path):
    s = build_settings(tmp_path)
    async with harness(s, World(), media={"jellyfin": Toggle(raises=True)}) as (mon, _):
        assert await mon.check_once() is DEGRADED
        assert mon.summary()["components"]["jellyfin"]["detail"] == "error: RuntimeError"


async def test_ai_offline_wins_over_media(tmp_path):
    s = build_settings(tmp_path)
    async with harness(s, World(loaded=False), media={"radarr": Toggle(ok=False)}) as (mon, _):
        await mon.check_once()
        assert await mon.check_once() is OFFLINE


# --- surface ------------------------------------------------------------------------------

async def test_summary_and_public_mapping(tmp_path):
    s = build_settings(tmp_path)
    async with harness(s, World(), media={"radarr": Toggle()}) as (mon, _):
        await mon.check_once()
        summary = mon.summary()
        assert summary["availability"] == "online"
        assert summary["public"] == "online"
        assert summary["accepts_new_requests"] is True
        assert set(summary["components"]) == {"hermes", "lmstudio", "radarr"}
        assert s.hermes_webhook_secret.get_secret_value() not in str(summary)
        assert OFFLINE.public == "offline" and OFFLINE.accepts_new_requests is False


async def test_run_loops_until_stop(tmp_path):
    s = build_settings(tmp_path, health_poll_interval_s=1)
    async with harness(s, World()) as (mon, _):
        stop = asyncio.Event()
        task = asyncio.create_task(mon.run(stop))
        await asyncio.sleep(0.05)
        assert mon.summary()["checked"]
        stop.set()
        await asyncio.wait_for(task, timeout=2)


async def test_service_unreachable_event_emitted_once_per_episode(tmp_path):
    s = build_settings(tmp_path, max_retries=3, outage_grace_s=0)
    conn = await db.connect(s.db_path)
    try:
        repo = db.Repo(conn)
        w = World()
        async with harness(s, w) as (mon, _):
            core = Core(s, repo, mon)
            mon.bind(core)
            await mon.check_once()
            w.hermes = "down"
            for _ in range(5):
                await mon.check_once()
            cur = await conn.execute("SELECT code, payload FROM events WHERE code=?",
                                     (EventCode.SERVICE_UNREACHABLE.value,))
            rows = await cur.fetchall()
            assert len(rows) == 1
    finally:
        await conn.close()


class FakeOwner:
    def __init__(self):
        self.alerts: list[str] = []

    async def send_approval_card(self, req, kind, token, body):
        return 1

    async def send_alert(self, text, *, request=None):
        self.alerts.append(text)


async def test_ai_transition_alerts_owner_once_each_way(tmp_path):
    s = build_settings(tmp_path, ai_alerts=True)
    conn = await db.connect(s.db_path)
    try:
        repo = db.Repo(conn)
        w = World()
        async with harness(s, w) as (mon, _):
            core = Core(s, repo, mon)
            core.owner = FakeOwner()
            mon.bind(core)
            await mon.check_once()  # first ever check: recorded silently
            assert core.owner.alerts == []
            w.hermes = "down"
            await mon.check_once()
            await mon.check_once()  # OFFLINE now
            await mon.check_once()  # still OFFLINE: no repeat
            assert len(core.owner.alerts) == 1 and "OFFLINE" in core.owner.alerts[0]
            w.hermes = "ok"
            await mon.check_once()
            assert len(core.owner.alerts) == 2 and "back ONLINE" in core.owner.alerts[1]
    finally:
        await conn.close()


async def test_ai_changes_are_silent_by_default(tmp_path):
    s = build_settings(tmp_path)
    conn = await db.connect(s.db_path)
    try:
        repo = db.Repo(conn)
        w = World()
        async with harness(s, w) as (mon, _):
            core = Core(s, repo, mon)
            core.owner = FakeOwner()
            mon.bind(core)
            await mon.check_once()
            w.loaded = False
            for _ in range(5):
                await mon.check_once()
            w.loaded = True
            await mon.check_once()
            assert core.owner.alerts == []
    finally:
        await conn.close()


async def test_outages_wait_for_grace_and_are_grouped(tmp_path):
    s = build_settings(tmp_path, max_retries=2, outage_grace_s=180)
    now = [1000.0]
    conn = await db.connect(s.db_path)
    try:
        repo = db.Repo(conn)
        w = World()
        radarr, sonarr = Toggle(), Toggle()
        async with harness(s, w, media={"radarr": radarr, "sonarr": sonarr}, clock=lambda: now[0]) as (mon, _):
            core = Core(s, repo, mon)
            mon.bind(core)
            await mon.check_once()
            radarr.ok = sonarr.ok = False  # the arr stack restarts
            for _ in range(4):
                now[0] += 30
                await mon.check_once()
            cur = await conn.execute("SELECT payload FROM events WHERE code=?", (EventCode.SERVICE_UNREACHABLE.value,))
            assert await cur.fetchall() == []  # 120 s: still inside the grace period
            for _ in range(3):
                now[0] += 30
                await mon.check_once()
            cur = await conn.execute("SELECT payload FROM events WHERE code=?", (EventCode.SERVICE_UNREACHABLE.value,))
            rows = await cur.fetchall()
            assert len(rows) == 1 and '"service": "radarr, sonarr"' in rows[0]["payload"]
    finally:
        await conn.close()


@pytest.mark.parametrize(("provider", "url", "routes", "expect_ok"), [
    ("openai", "https://ai.example/v1",
     [("GET", "https://ai.example/v1/models", 200, {"data": [{"id": "m1"}, {"id": "m2"}]})], True),
    ("openai", "https://ai.example/v1",
     [("GET", "https://ai.example/v1/models", 200, {"data": [{"id": "other"}]})], False),
    ("anthropic", "https://anthropic.example",
     [("GET", "https://anthropic.example/v1/models/m1", 200, {"id": "m1"})], True),
    ("anthropic", "https://anthropic.example",
     [("GET", "https://anthropic.example/v1/models/m1", 404, {"error": {}})], False),
    ("ollama", "http://ollama.example:11434",
     [("GET", "http://ollama.example:11434/api/tags", 200, {"models": [{"name": "m1:latest"}]}),
      ("GET", "http://ollama.example:11434/api/ps", 200, {"models": [{"name": "m1:latest"}]})], True),
    ("ollama", "http://ollama.example:11434",
     [("GET", "http://ollama.example:11434/api/tags", 200, {"models": [{"name": "m1"}]}),
      ("GET", "http://ollama.example:11434/api/ps", 200, {"models": []})], False),  # installed, not loaded
])
async def test_ai_provider_model_checks(tmp_path, provider, url, routes, expect_ok):
    s = build_settings(tmp_path, ai_provider=provider, ai_url=url, ai_model="m1", ai_api_key=SecretStr("k"))
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        for method, u, status, body in routes:
            router.request(method, u).mock(return_value=httpx.Response(status, json=body))
        mon = HealthMonitor(s)
        try:
            res = await mon._check_lmstudio()
        finally:
            await mon.aclose()
    assert res.ok is expect_ok
