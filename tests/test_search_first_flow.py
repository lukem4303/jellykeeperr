"""Search-first request flow (docs/REQUEST_FLOW.md): nothing is grabbed before one exact release is approved.

respx mocks Prowlarr, Radarr, Sonarr, qBittorrent and ipify. No real network.
"""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from jellybot.bots import render
from jellybot.core import YEAR_REQUIRED_MESSAGE
from jellybot.db import StaleState
from jellybot.models import ApprovalKind, MediaType, RequestSource
from jellybot.models import RequestState as S
from jellybot.state_machine import IllegalTransition
from tests.pipeline_harness import (
    GB,
    approve,
    arr_release,
    calls,
    configure,
    count_events,
    dry_run_in_library_route,
    grabbed,
    make_core,
    new_movie,
    pipeline,
    prow,
    reject,
    request_cards,
    vpn_for,
    wire_prowlarr,
    wire_radarr,
    wire_tunnel,
)


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as r:
        yield r


def grab_posts(router) -> list[dict]:
    return [json.loads(c.request.content) for c in calls(router, "POST", "/api/v3/release")]


def arr_writes(router) -> list:
    return calls(router, "POST", "/api/v3/movie") + calls(router, "POST", "/api/v3/release")


# --- submit ----------------------------------------------------------------------------------------

async def test_movie_without_year_is_rejected(settings, repo):
    core, _owner = make_core(settings, repo)
    res = await core.submit_request(source=RequestSource.DISCORD, idempotency_key="no-year", requester_id="u",
                                    requester_name="U", media_type=MediaType.MOVIE, title="Nosferatu", year=None,
                                    season=None)
    assert not res.ok and res.message == YEAR_REQUIRED_MESSAGE


async def test_submit_creates_resolving_request_and_sends_no_card(settings, repo):
    core, owner = make_core(settings, repo)
    req = await new_movie(core, repo)
    assert req.state == S.RESOLVING.value
    assert owner.cards == [] and owner.alerts == []


# --- search: read-only, indexer filter, identity, proposal ---------------------------------------------

async def test_results_from_indexers_radarr_does_not_use_are_ignored(settings, repo, router):
    configure(settings, dry_run=False)
    wire_prowlarr(router, [prow("g-d", indexer="IndexerD", seeders=500), prow("g1", seeders=50)])
    wire_radarr(router, [])
    core, owner = make_core(settings, repo)
    req = await new_movie(core, repo)
    await pipeline(core, settings).tick()
    cards = request_cards(owner)
    assert len(cards) == 1 and cards[0][1]["release"]["guid"] == "g1"
    search = cards[0][1]["search"]
    assert {k: search[k] for k in ("results", "ignored_indexer", "ignored_identity")} == {
        "results": 2, "ignored_indexer": 1, "ignored_identity": 0}
    assert search["indexers"]["unused"] == {"IndexerD": 1} and search["indexers"]["results"] == {"IndexerA": 1}
    text = render.tg_card_html(await repo.get(req.id), ApprovalKind.REQUEST, cards[0][1], dry_run=False)
    assert "Indexers (Radarr)" in text and "Not usable (indexer down or not in Radarr): IndexerD 1" in text
    assert (await repo.get(req.id)).state == S.AWAITING_APPROVAL.value


async def test_identity_mismatch_is_excluded(settings, repo, router):
    configure(settings, dry_run=False)
    wire_prowlarr(router, [
        prow("g-wrong-year", title="Nosferatu.1921.1080p.WEB-DL.x265-GRP", tmdb=None, seeders=400),
        prow("g-wrong-tmdb", tmdb=999999, seeders=300),
        prow("g-ok", tmdb=None, seeders=50),
    ])
    wire_radarr(router, [])
    core, owner = make_core(settings, repo)
    await new_movie(core, repo)
    await pipeline(core, settings).tick()
    (_, body), = request_cards(owner)
    assert body["release"]["guid"] == "g-ok"
    assert body["search"]["ignored_identity"] == 2


async def test_best_qualifying_release_is_proposed_with_the_full_card_payload(settings, repo, router):
    configure(settings, dry_run=False)
    wire_prowlarr(router, [
        prow("g-small", seeders=30, size=3 * GB, leechers=2),
        prow("g-best", seeders=312, leechers=41, size=int(2.41 * GB), indexer="IndexerB"),
    ])
    wire_radarr(router, [])
    core, owner = make_core(settings, repo)
    req = await new_movie(core, repo)
    await pipeline(core, settings).tick()

    (token, body), = request_cards(owner)
    rel = body["release"]
    assert rel["guid"] == "g-best" and rel["title"] == "Nosferatu.1922.1080p.WEB-DL.x265-GRP"
    assert rel["size_bytes"] == int(2.41 * GB) and rel["seeders"] == 312 and rel["leechers"] == 41
    assert rel["peers"] == 353 and rel["indexer"] == "IndexerB" and rel["resolution"] == 1080
    assert rel["codec"] == "hevc" and rel["source"] == "webdl" and rel["info_url"] == "https://info.test/g-best"
    assert body["title"] == "Nosferatu" and body["year"] == 1922 and body["requester"] == "U"
    assert all(c["ok"] for c in body["policy_checks"])
    row = await repo.get(req.id)
    assert row.state == S.AWAITING_APPROVAL.value
    assert await repo.get_approval(token) and (await repo.get_approval(token))["kind"] == "request"


async def test_no_media_stack_write_happens_before_approval(settings, repo, router):
    configure(settings, dry_run=False)
    wire_prowlarr(router, [prow("g1")])
    radarr = wire_radarr(router, [arr_release("g1")])
    core, owner = make_core(settings, repo)
    await new_movie(core, repo)
    pl = pipeline(core, settings)
    for _ in range(3):
        await pl.tick()
    assert arr_writes(router) == []
    assert not radarr.add.called and not radarr.grab.called and not radarr.search.called
    assert len(request_cards(owner)) == 1


async def test_no_qualifying_release_goes_to_exception_with_near_miss_cards_and_event(settings, repo, router):
    configure(settings, dry_run=False)
    wire_prowlarr(router, [prow("g-weak", seeders=5)])
    wire_radarr(router, [])
    core, owner = make_core(settings, repo)
    req = await new_movie(core, repo)
    await pipeline(core, settings).tick()
    assert (await repo.get(req.id)).state == S.AWAITING_EXCEPTION.value
    (_token, body), = request_cards(owner, "exception")
    assert body["release"]["guid"] == "g-weak"
    assert body["violations"] and body["violations"][0]["rule"] == "seeders"
    assert await count_events(repo, "NO_QUALIFYING_RELEASE") == 1
    assert request_cards(owner) == []


async def test_zero_results_goes_to_exception_with_an_explanatory_alert(settings, repo, router):
    configure(settings, dry_run=False)
    wire_prowlarr(router, [])
    wire_radarr(router, [])
    core, owner = make_core(settings, repo)
    req = await new_movie(core, repo)
    await pipeline(core, settings).tick()
    assert (await repo.get(req.id)).state == S.AWAITING_EXCEPTION.value
    assert owner.cards == []
    assert any("no release found" in a and "0 result(s)" in a for a in owner.alerts)


async def test_tv_search_uses_the_season_query_and_proposes_a_complete_pack(settings, repo, router):
    configure(settings, dry_run=False)
    search = wire_prowlarr(router, [prow("g-pack", title="The.Lucy.Show.S03.1080p.WEB-DL.x265-GRP", tmdb=None,
                                         size=12 * GB, seeders=60)])
    router.get(path="/api/v3/series/lookup").mock(return_value=httpx.Response(200, json=[
        {"title": "The Lucy Show", "year": 1962, "tvdbId": 412, "imdbId": None}]))
    router.get(path="/api/v3/series").mock(return_value=httpx.Response(200, json=[]))
    core, owner = make_core(settings, repo)
    res = await core.submit_request(source=RequestSource.DISCORD, idempotency_key="tv-bear", requester_id="u",
                                    requester_name="U", media_type=MediaType.TV, title="The Lucy Show", year=1962,
                                    season="season 3")
    assert res.ok and res.request.season == 3
    await pipeline(core, settings).tick()
    params = search.calls.last.request.url.params
    assert params["query"] == "The Lucy Show S03" and params["categories"] == "5000"
    (_, body), = request_cards(owner)
    assert body["release"]["guid"] == "g-pack" and body["media_type"] == "tv" and body["season"] == 3


# --- approval -> GRABBING -> exact grab ---------------------------------------------------------------

async def test_approval_adds_unmonitored_then_grabs_exactly_the_approved_guid(settings, repo, router):
    configure(settings, dry_run=False)
    wire_prowlarr(router, [prow("g1")])
    radarr = wire_radarr(router, [arr_release("g1")], history=[grabbed("g1")])
    core, owner = make_core(settings, repo)
    req = await new_movie(core, repo)
    pl = pipeline(core, settings)
    await pl.tick()
    (token, _body), = request_cards(owner)
    assert arr_writes(router) == []

    await approve(core, token)
    assert (await repo.get(req.id)).state == S.GRABBING.value
    await pl.tick()

    add = json.loads(radarr.add.calls.last.request.content)
    assert add["monitored"] is False and add["addOptions"]["searchForMovie"] is False
    assert grab_posts(router) == [{"guid": "g1", "indexerId": 1}]
    row = await repo.get(req.id)
    assert row.state == S.QUEUED.value and row.download_id == "ABC123" and row.release_guid == "g1"


async def test_match_by_title_and_size_when_the_guids_differ(settings, repo, router):
    configure(settings, dry_run=False)
    wire_prowlarr(router, [prow("prowlarr-guid", size=2 * GB)])
    wire_radarr(router, [arr_release("arr-guid", size=int(2 * GB * 1.005), indexer_id=9)],
                history=[grabbed("arr-guid")])
    core, owner = make_core(settings, repo)
    req = await new_movie(core, repo)
    pl = pipeline(core, settings)
    await pl.tick()
    (token, _), = request_cards(owner)
    await approve(core, token)
    await pl.tick()
    assert grab_posts(router) == [{"guid": "arr-guid", "indexerId": 9}]
    assert (await repo.get(req.id)).state == S.QUEUED.value


async def test_approved_release_missing_in_the_arr_is_reproposed_and_never_grabs_another(settings, repo, router):
    configure(settings, dry_run=False)
    wire_prowlarr(router, [prow("g1", seeders=300), prow("g2", seeders=100, size=3 * GB)])
    # The *arr no longer lists the approved release (and only offers a different one).
    radarr = wire_radarr(router, [arr_release("g2", size=3 * GB, seeders=100)])
    core, owner = make_core(settings, repo)
    req = await new_movie(core, repo)
    pl = pipeline(core, settings)
    await pl.tick()
    (token, body), = request_cards(owner)
    assert body["release"]["guid"] == "g1"
    await approve(core, token)
    await pl.tick()

    assert not radarr.grab.called and grab_posts(router) == []
    row = await repo.get(req.id)
    assert row.state == S.AWAITING_APPROVAL.value and row.release_guid is None
    reproposed = request_cards(owner)[-1][1]
    assert reproposed["release"]["guid"] == "g1"  # the ranking offers it again: the owner decides, not Jellykeeperr
    assert any("no longer available" in a for a in owner.alerts)


async def test_vpn_failing_in_grabbing_means_no_grab_and_no_arr_write(settings, repo, router):
    configure(settings, dry_run=False)
    wire_prowlarr(router, [prow("g1")])
    radarr = wire_radarr(router, [arr_release("g1")])
    tunnel = wire_tunnel(settings, router, status="disconnected")
    core, owner = make_core(settings, repo)
    req = await new_movie(core, repo)
    pl = pipeline(core, settings, vpn=vpn_for(settings))
    await pl.tick()
    (token, _), = request_cards(owner)
    await approve(core, token)
    await pl.tick()
    assert tunnel.call_count == 1
    assert not radarr.add.called and not radarr.grab.called and grab_posts(router) == []
    row = await repo.get(req.id)
    assert row.state == S.GRABBING.value and row.retries == 1
    assert any("download blocked, VPN check failed" in a for a in owner.alerts)


async def test_dry_run_in_grabbing_never_grabs_and_fails_as_dry_run(settings, repo, router):
    configure(settings, dry_run=True)
    wire_prowlarr(router, [prow("g1")])
    radarr = wire_radarr(router, [arr_release("g1")])
    dry_run_in_library_route(router)
    core, owner = make_core(settings, repo)
    req = await new_movie(core, repo)
    pl = pipeline(core, settings)
    await pl.tick()
    (token, _), = request_cards(owner)
    await approve(core, token)
    await pl.tick()
    assert not radarr.grab.called and grab_posts(router) == []
    row = await repo.get(req.id)
    assert row.state == S.FAILED.value and row.error_code == "dry_run"
    assert any(a.startswith("DRY RUN: would grab Nosferatu.1922.1080p") for a in owner.alerts)


async def test_exception_approval_grabs_exactly_the_approved_near_miss(settings, repo, router):
    configure(settings, dry_run=False)
    wire_prowlarr(router, [prow("g-weak", seeders=5)])
    wire_radarr(router, [arr_release("g-weak", seeders=5)], history=[grabbed("g-weak", "DEF456")])
    core, owner = make_core(settings, repo)
    req = await new_movie(core, repo)
    pl = pipeline(core, settings)
    await pl.tick()
    (token, _body), = request_cards(owner, "exception")
    await approve(core, token)
    await pl.tick()
    assert grab_posts(router) == [{"guid": "g-weak", "indexerId": 1}]
    row = await repo.get(req.id)
    assert row.state == S.QUEUED.value and row.download_id == "DEF456"


async def test_find_another_excludes_the_offered_release_and_searches_again(settings, repo, router):
    configure(settings, dry_run=False)
    wire_prowlarr(router, [prow("g1", seeders=300), prow("g2", seeders=200)])
    radarr = wire_radarr(router, [])
    core, owner = make_core(settings, repo)
    req = await new_movie(core, repo)
    pl = pipeline(core, settings)
    await pl.tick()
    (first_token, first), = request_cards(owner)
    assert first["release"]["guid"] == "g1"
    alt = [a for a in await repo.pending_approvals() if a["kind"] == ApprovalKind.ALTERNATIVE.value]
    assert len(alt) == 1  # the "Find another" sibling shown on the same card
    await approve(core, alt[0]["token"])
    await pl.tick()

    assert json.loads(await repo.kv_get(f"excluded:{req.id}")) == ["g1"]
    assert (await repo.get(req.id)).state == S.AWAITING_APPROVAL.value
    cards = request_cards(owner)
    assert cards[-1][1]["release"]["guid"] == "g2"
    assert (await repo.get_approval(first_token))["status"] == "superseded"
    assert not radarr.grab.called and grab_posts(router) == []


async def test_rejecting_the_request_never_touches_the_media_stack(settings, repo, router):
    configure(settings, dry_run=False)
    wire_prowlarr(router, [prow("g1")])
    radarr = wire_radarr(router, [arr_release("g1")])
    core, owner = make_core(settings, repo)
    req = await new_movie(core, repo)
    pl = pipeline(core, settings)
    await pl.tick()
    (token, _), = request_cards(owner)
    assert (await reject(core, token)).startswith("Rejected")
    await pl.tick()
    assert (await repo.get(req.id)).state == S.REJECTED.value
    assert arr_writes(router) == [] and not radarr.search.called


async def test_pipeline_never_posts_a_release_outside_grabbing(settings, repo, router):
    """Every search outcome (proposal, exception, zero results, identity choice) leaves the grab alone."""
    configure(settings, dry_run=False)
    wire_prowlarr(router, [prow("g-weak", seeders=5)])
    grab = wire_radarr(router, []).grab
    core, _owner = make_core(settings, repo)
    req = await new_movie(core, repo)
    pl = pipeline(core, settings)
    await pl.tick()
    assert (await repo.get(req.id)).state == S.AWAITING_EXCEPTION.value
    assert not grab.called
    with pytest.raises(IllegalTransition):  # GRABBING is reachable only from an owner-approval state
        await repo.transition(req.id, S.QUEUED, actor="test", expect=S.AWAITING_EXCEPTION)


async def test_grabbing_cannot_be_entered_from_resolving(settings, repo):
    core, _owner = make_core(settings, repo)
    req = await new_movie(core, repo)
    with pytest.raises(IllegalTransition):
        await repo.transition(req.id, S.GRABBING, actor="test", expect=S.RESOLVING)
    with pytest.raises(StaleState):
        await repo.transition(req.id, S.AWAITING_APPROVAL, actor="test", expect=S.AWAITING_APPROVAL)


async def test_tv_without_year_is_rejected(settings, repo):
    from jellybot.core import YEAR_REQUIRED_MESSAGE, Core
    from jellybot.models import Availability, MediaType, RequestSource

    class _A:
        state = Availability.ONLINE

        def summary(self):
            return {}

    core = Core(settings, repo, _A())
    res = await core.submit_request(source=RequestSource.DISCORD, idempotency_key="d:tv", requester_id="u",
                                    requester_name="U", media_type=MediaType.TV, title="Flash Gordon", year=None,
                                    season="s01")
    assert not res.ok and res.message == YEAR_REQUIRED_MESSAGE
    assert await repo.get_by_public_id("R1") is None


def test_foreign_language_release_is_hard_excluded():
    from jellybot import policy
    from jellybot.models import Codec, MediaType, ReleaseCandidate

    p = policy.Policy(media_type=MediaType.TV, expected_season=1, expected_episode=6,
                      blocked_language_tags=("subfrench", "vostfr"))
    fr = ReleaseCandidate(guid="a", indexer_id=1, title="Show S01E06 SUBFRENCH 1080p WEB-DL x264", size_bytes=10**9,
                          seeders=100, resolution=1080, codec=Codec.H264, source="webdl", season_number=1,
                          episode_numbers=(6,))
    en = ReleaseCandidate(guid="b", indexer_id=1, title="Show S01E06 1080p WEB-DL x264-GRP", size_bytes=10**9,
                          seeders=50, resolution=1080, codec=Codec.H264, source="webdl", season_number=1,
                          episode_numbers=(6,))
    r = policy.rank([fr, en], p)
    assert r.selected.candidate.guid == "b"
    assert [x.candidate.guid for x in r.excluded] == ["a"]
    assert not r.near_misses


async def test_all_arr_indexers_disabled_means_no_card(settings, repo):
    import httpx
    import respx

    from jellybot.services.radarr import RadarrClient

    settings.radarr_url = "http://radarr.test"
    settings.radarr_api_key = __import__("pydantic").SecretStr("k" * 32)
    with respx.mock(base_url="http://radarr.test", assert_all_mocked=True) as r:
        r.get("/api/v3/indexer").mock(return_value=httpx.Response(200, json=[
            {"id": 1, "name": "IndexerA (Prowlarr)", "enableInteractiveSearch": True},
            {"id": 2, "name": "IndexerL (Prowlarr)", "enableInteractiveSearch": False}]))
        r.get("/api/v3/indexerstatus").mock(return_value=httpx.Response(200, json=[
            {"indexerId": 1, "disabledTill": "2999-01-01T00:00:00Z"}]))
        names = await RadarrClient(settings).working_indexer_names()
    assert names == set()
