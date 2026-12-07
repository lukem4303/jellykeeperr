"""Indexer gate: "every indexer down" -> one Test All (cooldown) -> accept / refuse + owner alert.

respx mocks Radarr and Sonarr (per host); the fake *arr keeps its indexer state so Test All can heal it.
No real network.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
import respx

from jellybot.bots.render import failure_detail
from jellybot.indexers import REFUSED_MESSAGE, IndexerGuard
from jellybot.models import MediaType, RequestSource
from jellybot.models import RequestState as S
from jellybot.services.radarr import RadarrClient
from jellybot.services.sonarr import SonarrClient
from tests.pipeline_harness import (
    configure,
    count_events,
    make_core,
    new_movie,
    pipeline,
    prow,
    request_cards,
    wire_radarr,
)

T0 = 1_000_000.0
INDEXERS = [
    {"id": 1, "name": "IndexerA (Prowlarr)", "enableInteractiveSearch": True},
    {"id": 2, "name": "IndexerB (Prowlarr)", "enableInteractiveSearch": True},
]
FAILURES = {1: "429 Too Many Requests", 2: "Cloudflare challenge"}
DOWN_TEXT = ("Radarr's indexers are all down (2 failing: IndexerA — 429 Too Many Requests, "
             "IndexerB — Cloudflare challenge)")


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as r:
        yield r


class Clock:
    def __init__(self, t: float = T0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def wire_arr(router, host: str, *, down: bool, heal_works: bool) -> SimpleNamespace:
    """A fake Radarr/Sonarr indexer API on `host`. Test All clears `down` only when heal_works."""
    state = SimpleNamespace(down=down, testall=0)

    def status(request):
        if not state.down:
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=[{"indexerId": i["id"], "disabledTill": "2999-01-01T00:00:00Z"}
                                         for i in INDEXERS])

    def testall(request):
        state.testall += 1
        if heal_works:
            state.down = False
        results = [{"id": i["id"], "isValid": heal_works,
                    "validationFailures": [] if heal_works else [{"errorMessage": FAILURES[i["id"]]}]}
                   for i in INDEXERS]
        return httpx.Response(200, json=results)

    router.get(host=host, path="/api/v3/indexer").mock(return_value=httpx.Response(200, json=INDEXERS))
    router.get(host=host, path="/api/v3/indexerstatus").mock(side_effect=status)
    router.post(host=host, path="/api/v3/indexer/testall").mock(side_effect=testall)
    return state


def count_test_all(router, host: str) -> int:
    return sum(1 for c in router.calls if c.request.url.host == host and c.request.url.path.endswith("/testall"))


def guard_for(settings, repo, clock: Clock) -> IndexerGuard:
    arrs = {"movie": RadarrClient(settings, retries=0), "tv": SonarrClient(settings, retries=0)}
    return IndexerGuard(settings, repo, arrs, clock=clock)


def intake_core(settings, repo, clock: Clock):
    core, owner = make_core(settings, repo)
    core.indexers = guard_for(settings, repo, clock)
    return core, owner


async def submit(core, title: str = "Nosferatu", *, key: str | None = None):
    return await core.submit_request(
        source=RequestSource.DISCORD, idempotency_key=key or f"k-{title}", requester_id="u", requester_name="U",
        media_type=MediaType.MOVIE, title=title, year=1922, season=None)


async def request_count(repo) -> int:
    cur = await repo.conn.execute("SELECT COUNT(*) FROM requests")
    return (await cur.fetchone())[0]


async def event_payloads(repo, code: str) -> list[dict]:
    cur = await repo.conn.execute("SELECT payload FROM events WHERE code=?", (code,))
    return [json.loads(row[0]) for row in await cur.fetchall()]


# --- the guard ----------------------------------------------------------------------------------------

async def test_working_indexers_pass_without_test_all(settings, repo, router):
    configure(settings, dry_run=False)
    wire_arr(router, "radarr.test", down=False, heal_works=True)
    res = await guard_for(settings, repo, Clock()).ensure(MediaType.MOVIE, label="k")
    assert res.ok and res.working == 2 and not res.healed and not res.heal_attempted
    assert count_test_all(router, "radarr.test") == 0


async def test_movie_checks_radarr_and_tv_checks_sonarr(settings, repo, router):
    configure(settings, dry_run=False)
    wire_arr(router, "radarr.test", down=False, heal_works=True)
    sonarr = wire_arr(router, "sonarr.test", down=True, heal_works=True)
    guard = guard_for(settings, repo, Clock())

    movie = await guard.ensure(MediaType.MOVIE)
    assert movie.ok and movie.service == "radarr" and count_test_all(router, "sonarr.test") == 0

    tv = await guard.ensure(MediaType.TV)
    assert tv.ok and tv.service == "sonarr" and tv.healed
    assert count_test_all(router, "sonarr.test") == 1 and not sonarr.down


async def test_all_down_heals_once_and_the_request_is_accepted(settings, repo, router):
    configure(settings, dry_run=False)
    wire_arr(router, "radarr.test", down=True, heal_works=True)
    core, owner = intake_core(settings, repo, Clock())

    res = await submit(core)
    assert res.ok, res.message
    assert count_test_all(router, "radarr.test") == 1
    assert (await repo.get(res.request.id)).state == S.RESOLVING.value
    assert owner.alerts == [
        (f"ℹ️ Radarr's indexers were down; Jellykeeperr re-tested them and 2 are back. "
         f"Continuing with {res.request.public_id}.")
    ]
    assert owner.cards == []


async def test_still_down_refuses_alerts_owner_and_queues_event(settings, repo, router):
    configure(settings, dry_run=False)
    wire_arr(router, "radarr.test", down=True, heal_works=False)
    core, owner = intake_core(settings, repo, Clock())

    res = await submit(core)
    assert not res.ok and res.message == REFUSED_MESSAGE
    assert res.message == ("Searching is temporarily unavailable (the download indexers are down). "
                           "The owner has been notified — please try again later.")
    assert count_test_all(router, "radarr.test") == 1
    assert await request_count(repo) == 0

    assert len(owner.alerts) == 1
    assert owner.alerts[0].startswith("⚠️ " + DOWN_TEXT)
    assert "still failing. Check Prowlarr → Indexers, then press Test All in Radarr" in owner.alerts[0]

    (payload,) = await event_payloads(repo, "SERVICE_UNREACHABLE")
    assert payload["diagnostics"] == {"service": "radarr", "failing": [
        "IndexerA — 429 Too Many Requests", "IndexerB — Cloudflare challenge"],
        "healed_attempted": True}
    assert payload["permitted_actions"] == ["wait"]
    assert payload["task"].startswith("Sonarr/Radarr report all indexers down")


async def test_heal_and_alert_cooldowns_hold_for_15_minutes(settings, repo, router):
    configure(settings, dry_run=False)
    wire_arr(router, "radarr.test", down=True, heal_works=False)
    clock = Clock()
    core, owner = intake_core(settings, repo, clock)

    assert not (await submit(core, "Nosferatu")).ok
    assert count_test_all(router, "radarr.test") == 1 and len(owner.alerts) == 1

    clock.t = T0 + 60  # second request inside the cooldown: refused, but no new Test All and no new alert
    res = await submit(core, "Arrival")
    assert not res.ok and res.message == REFUSED_MESSAGE
    assert count_test_all(router, "radarr.test") == 1
    assert len(owner.alerts) == 1

    clock.t = T0 + 901  # past both cooldowns: one more Test All and one more alert
    assert not (await submit(core, "Charade")).ok
    assert count_test_all(router, "radarr.test") == 2
    assert len(owner.alerts) == 2


async def test_guard_never_raises_on_arr_errors(settings, repo, router):
    configure(settings, dry_run=False)
    router.get(host="radarr.test", path="/api/v3/indexer").mock(return_value=httpx.Response(500, text="boom"))
    core, owner = intake_core(settings, repo, Clock())

    res = await submit(core)
    assert not res.ok and res.message == REFUSED_MESSAGE
    assert owner.alerts == [] and await count_events(repo, "SERVICE_UNREACHABLE") == 0
    assert await request_count(repo) == 0


async def test_test_all_transport_error_is_an_unreachable_refusal(settings, repo, router):
    configure(settings, dry_run=False)
    router.get(host="radarr.test", path="/api/v3/indexer").mock(return_value=httpx.Response(200, json=INDEXERS))
    router.get(host="radarr.test", path="/api/v3/indexerstatus").mock(return_value=httpx.Response(200, json=[
        {"indexerId": i["id"], "disabledTill": "2999-01-01T00:00:00Z"} for i in INDEXERS]))
    router.post(host="radarr.test", path="/api/v3/indexer/testall").mock(side_effect=httpx.ConnectError("refused"))

    res = await guard_for(settings, repo, Clock()).ensure(MediaType.MOVIE)
    assert not res.ok and res.unreachable and res.heal_attempted


async def test_test_all_names_map_ids_and_report_errors(settings, repo, router):
    configure(settings, dry_run=False)
    wire_arr(router, "radarr.test", down=True, heal_works=False)
    out = await RadarrClient(settings, retries=0).test_all_indexers()
    assert out == [("IndexerA", False, "429 Too Many Requests"), ("IndexerB", False, "Cloudflare challenge")]


def test_failure_detail_for_paused_search():
    assert failure_detail("indexers_unavailable") == "Paused — search sources are down; the owner has been notified"


# --- pipeline: the same self-heal before the search gives up ---------------------------------------------

async def test_pipeline_heals_before_searching(settings, repo, router):
    configure(settings, dry_run=False)
    wire_arr(router, "radarr.test", down=True, heal_works=True)
    router.get(path="/api/v1/search").mock(return_value=httpx.Response(200, json=[prow("g1")]))
    wire_radarr(router, [])
    core, owner = make_core(settings, repo)
    core.indexers = guard_for(settings, repo, Clock())
    req = await new_movie(core, repo)

    await pipeline(core, settings).tick()
    assert count_test_all(router, "radarr.test") == 1
    assert len(request_cards(owner)) == 1
    assert any("indexers were down" in a and req.public_id in a for a in owner.alerts)


async def test_pipeline_still_down_retries_without_a_card(settings, repo, router):
    configure(settings, dry_run=False)
    wire_arr(router, "radarr.test", down=True, heal_works=False)
    router.get(path="/api/v1/search").mock(return_value=httpx.Response(200, json=[prow("g1")]))
    wire_radarr(router, [])
    core, owner = make_core(settings, repo)
    req = await new_movie(core, repo)  # submitted while the gate is off; the pipeline meets the outage
    core.indexers = guard_for(settings, repo, Clock())

    await pipeline(core, settings).tick()
    assert count_test_all(router, "radarr.test") == 1
    assert request_cards(owner) == []
    assert (await repo.get(req.id)).retries == 1


async def test_working_indexers_fall_back_to_health_when_status_endpoint_missing(settings):
    import httpx
    import respx
    from pydantic import SecretStr

    from jellybot.services.radarr import RadarrClient

    settings.radarr_url = "http://radarr.test"
    settings.radarr_api_key = SecretStr("k" * 32)
    with respx.mock(base_url="http://radarr.test", assert_all_mocked=True) as r:
        r.get("/api/v3/indexer").mock(return_value=httpx.Response(200, json=[
            {"id": 1, "name": "IndexerA (Prowlarr)", "enableInteractiveSearch": True},
            {"id": 2, "name": "IndexerE (Prowlarr)", "enableInteractiveSearch": True},
            {"id": 3, "name": "IndexerC (Prowlarr)", "enableInteractiveSearch": True}]))
        r.get("/api/v3/indexerstatus").mock(return_value=httpx.Response(404))
        health = r.get("/api/v3/health").mock(return_value=httpx.Response(200, json=[
            {"source": "IndexerLongTermStatusCheck",
             "message": "Indexers unavailable due to failures for more than 6 hours: IndexerC (Prowlarr), "
                        "IndexerE (Prowlarr)"}]))
        assert await RadarrClient(settings).working_indexer_names() == {"indexera"}
        health.mock(return_value=httpx.Response(200, json=[
            {"source": "IndexerSearchCheck",
             "message": "All search-capable indexers are temporarily unavailable due to recent indexer errors"}]))
        assert await RadarrClient(settings).working_indexer_names() == set()
