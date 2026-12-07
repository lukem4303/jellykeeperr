"""PipelineWorker: identity, search, approval -> grab, VPN gate, alternatives, service errors. respx-mocked; no network.

The search-first flow itself (exact guid, title+size match, re-proposal, dry run, exception grab, find another)
lives in test_search_first_flow.py. Shared helpers: tests/pipeline_harness.py.
"""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from jellybot.models import ApprovalKind, ApprovalStatus
from jellybot.models import RequestState as S
from tests.pipeline_harness import (
    TMDB_NOSFERATU,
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


async def queued_request(core, repo, *, guid="g1", download_id="ABC123"):
    """A request in QUEUED with a live download, reached through the real states."""
    req = await new_movie(core, repo)
    req = await repo.transition(req.id, S.SEARCHING, actor="test", expect=S.RESOLVING)
    req = await repo.transition(req.id, S.AWAITING_APPROVAL, actor="test", expect=S.SEARCHING)
    req = await repo.transition(req.id, S.GRABBING, actor="test", expect=S.AWAITING_APPROVAL)
    req = await repo.transition(req.id, S.QUEUED, actor="test", expect=S.GRABBING, download_id=download_id,
                                release_guid=guid, release_indexer_id=1, arr_id=7, tmdb_id=TMDB_NOSFERATU,
                                canonical_title="Nosferatu", year=1922)
    return req


# --- identity ----------------------------------------------------------------------------------------

async def test_ambiguous_lookup_goes_to_identity_choice(settings, repo, router):
    configure(settings, dry_run=False)
    router.get(path="/api/v3/movie/lookup").mock(return_value=httpx.Response(200, json=[
        {"title": "Nosferatu", "year": 1922, "tmdbId": 1},
        {"title": "Nosferatu", "year": 1922, "tmdbId": 2},
    ]))
    wire_prowlarr(router, [prow("g1")])
    core, owner = make_core(settings, repo)
    req = await new_movie(core, repo)
    await pipeline(core, settings).tick()
    assert (await repo.get(req.id)).state == S.AWAITING_IDENTITY.value
    assert await count_events(repo, "MEDIA_AMBIGUOUS") == 1
    assert [k for k, _t, _b in owner.cards].count("identity") == 2  # both options clickable
    assert request_cards(owner) == []  # no release card until the title is confirmed


async def test_resolving_is_read_only_on_the_media_stack(settings, repo, router):
    configure(settings, dry_run=False)
    wire_prowlarr(router, [])
    radarr = wire_radarr(router, [])
    core, _owner = make_core(settings, repo)
    await new_movie(core, repo)
    await pipeline(core, settings).tick()
    assert calls(router, "POST", "/api/v3/movie") == [] and not radarr.grab.called


# --- service errors ----------------------------------------------------------------------------------

async def test_service_error_event_and_alert_are_per_request(settings, repo, router):
    configure(settings, dry_run=False)
    settings.max_retries = 1
    router.get(path="/api/v3/movie/lookup").mock(return_value=httpx.Response(400, json={"message": "bad"}))
    core, owner = make_core(settings, repo)
    pl = pipeline(core, settings)
    req = await new_movie(core, repo)
    await pl.tick()
    assert (await repo.get(req.id)).state == S.FAILED.value
    assert await count_events(repo, "SERVICE_UNREACHABLE") == 1
    assert len(owner.alerts) == 1

    req2 = await new_movie(core, repo, title="Charade", year=1963)
    await pl.tick()
    assert (await repo.get(req2.id)).state == S.FAILED.value
    assert await count_events(repo, "SERVICE_UNREACHABLE") == 2
    assert len(owner.alerts) == 2


async def test_prowlarr_unreachable_while_searching_retries_then_fails_the_request(settings, repo, router):
    configure(settings, dry_run=False)
    settings.max_retries = 1
    wire_radarr(router, [])
    router.get(path="/api/v1/search").mock(side_effect=httpx.ConnectError("down"))
    router.get(path="/api/v3/indexer").mock(return_value=httpx.Response(200, json=[{"id": 1, "name": "idx (Prowlarr)", "enableInteractiveSearch": True}]))
    router.get(path="/api/v3/indexerstatus").mock(return_value=httpx.Response(200, json=[]))
    core, owner = make_core(settings, repo)
    req = await new_movie(core, repo)
    await pipeline(core, settings).tick()
    row = await repo.get(req.id)
    assert row.state == S.FAILED.value and row.error_code == "service_unreachable"
    assert any("prowlarr failed" in a for a in owner.alerts)


# --- VPN gate: fresh check in GRABBING, before any media-stack write -------------------------------------

async def _approved_candidate(settings, repo, core, router, *, status="connected", responses=None, dry_run=False):
    configure(settings, dry_run=dry_run)
    wire_prowlarr(router, [prow("g1")])
    radarr = wire_radarr(router, [arr_release("g1")], history=[grabbed("g1")])
    tunnel = wire_tunnel(settings, router, status=status, responses=responses)
    req = await new_movie(core, repo)
    pl = pipeline(core, settings, vpn=vpn_for(settings))
    await pl.tick()  # search only: the VPN is not checked while searching
    (token, _body), = request_cards(core.owner)
    assert tunnel.call_count == 0
    await approve(core, token)
    return req, pl, radarr, tunnel


async def test_grab_refused_without_post_when_tunnel_disconnected(settings, repo, router):
    core, owner = make_core(settings, repo)
    req, pl, radarr, tunnel = await _approved_candidate(settings, repo, core, router, status="disconnected")
    await pl.tick()
    assert not radarr.grab.called and calls(router, "POST", "/api/v3/release") == []
    assert not radarr.add.called  # the title is not even added while the VPN is down
    assert tunnel.call_count == 1
    row = await repo.get(req.id)
    assert row.state == S.GRABBING.value and row.retries == 1 and row.release_guid is None
    assert await count_events(repo, "SERVICE_UNREACHABLE") == 1
    assert any("download blocked, VPN check failed" in a for a in owner.alerts)


async def test_grab_proceeds_when_tunnel_connected(settings, repo, router):
    core, _owner = make_core(settings, repo)
    req, pl, radarr, _tunnel = await _approved_candidate(settings, repo, core, router, status="connected")
    await pl.tick()
    assert radarr.grab.called
    assert (await repo.get(req.id)).state == S.QUEUED.value


async def test_fresh_tunnel_check_before_each_grab_never_cached(settings, repo, router):
    """First GRABBING attempt sees a dropped tunnel (refused); the retry sees it connected. Two checks, one POST."""
    bad = httpx.Response(200, json={"server_state": {"connection_status": "disconnected",
                                                    "last_external_address_v4": "193.19.207.99"}})
    good = httpx.Response(200, json={"server_state": {"connection_status": "connected",
                                                     "last_external_address_v4": "193.19.207.99"}})
    core, _owner = make_core(settings, repo)
    req, pl, radarr, tunnel = await _approved_candidate(settings, repo, core, router, responses=[bad, good])
    await pl.tick()
    assert not radarr.grab.called and tunnel.call_count == 1
    pl._not_before.clear()  # skip the retry backoff; the next attempt must check again
    await pl.tick()
    assert tunnel.call_count == 2
    assert radarr.grab.call_count == 1
    assert (await repo.get(req.id)).state == S.QUEUED.value


async def test_vpn_required_false_reports_but_does_not_block(settings, repo, router):
    settings.vpn_required = False
    core, _owner = make_core(settings, repo)
    req, pl, radarr, _tunnel = await _approved_candidate(settings, repo, core, router, status="disconnected")
    await pl.tick()
    assert radarr.grab.called
    assert (await repo.get(req.id)).state == S.QUEUED.value


async def test_dry_run_reports_vpn_in_alert_and_still_grabs_nothing(settings, repo, router):
    core, owner = make_core(settings, repo)
    configure(settings, dry_run=True)
    radarr = wire_radarr(router, [arr_release("g1")])
    dry_run_in_library_route(router)
    tunnel = wire_tunnel(settings, router, status="connected")
    wire_prowlarr(router, [prow("g1")])
    req = await new_movie(core, repo)
    pl = pipeline(core, settings, vpn=vpn_for(settings))
    await pl.tick()
    (token, _), = request_cards(owner)
    await approve(core, token)
    await pl.tick()
    assert not radarr.grab.called and tunnel.call_count == 1
    alerts = [a for a in owner.alerts if a.startswith("DRY RUN: would grab")]
    assert alerts and "VPN ok, exit 193.19.x.x" in alerts[0]
    assert (await repo.get(req.id)).error_code == "dry_run"


async def test_dry_run_with_dropped_tunnel_reports_failure_without_raising(settings, repo, router):
    core, owner = make_core(settings, repo)
    configure(settings, dry_run=True)
    radarr = wire_radarr(router, [arr_release("g1")])
    dry_run_in_library_route(router)
    wire_tunnel(settings, router, status="disconnected")
    wire_prowlarr(router, [prow("g1")])
    req = await new_movie(core, repo)
    pl = pipeline(core, settings, vpn=vpn_for(settings))
    await pl.tick()
    (token, _), = request_cards(owner)
    await approve(core, token)
    await pl.tick()
    assert not radarr.grab.called
    assert any("VPN check FAILED" in a for a in owner.alerts)
    row = await repo.get(req.id)
    assert row.state == S.FAILED.value and row.error_code == "dry_run"


# --- alternatives (ALTERNATIVE approval) ----------------------------------------------------------------

async def test_alternative_removes_live_download_before_searching(settings, repo, router):
    configure(settings, dry_run=False)
    core, _owner = make_core(settings, repo)
    grab = wire_radarr(router, [arr_release("g1", seeders=5)]).grab
    wire_prowlarr(router, [prow("g1")])  # only the excluded guid remains
    queue = router.get(path="/api/v3/queue/details").mock(return_value=httpx.Response(200, json=[
        {"id": 55, "downloadId": "abc123", "title": "Nosferatu", "status": "downloading",
         "trackedDownloadState": "downloading", "size": 100, "sizeleft": 80},
    ]))
    delete = router.delete(path="/api/v3/queue/55").mock(return_value=httpx.Response(200))
    req = await queued_request(core, repo, guid="g1")
    token = await core.propose(await repo.get(req.id), ApprovalKind.ALTERNATIVE, {"action": "alternative"},
                               proposed_by="owner")
    await approve(core, token)
    await pipeline(core, settings).tick()

    assert queue.called and delete.call_count == 1
    assert delete.calls.last.request.url.params["blocklist"] == "true"
    assert not grab.called  # the excluded guid is not grabbed again; nothing else qualifies
    row = await repo.get(req.id)
    assert row.state == S.AWAITING_EXCEPTION.value and row.download_id is None
    assert json.loads(await repo.kv_get(f"excluded:{req.id}")) == ["g1"]


async def test_alternative_dry_run_does_not_remove_and_says_so(settings, repo, router):
    configure(settings, dry_run=True)
    core, owner = make_core(settings, repo)
    wire_radarr(router, [])
    wire_prowlarr(router, [])
    delete = router.delete(path="/api/v3/queue/55").mock(return_value=httpx.Response(200))
    req = await queued_request(core, repo, guid="g1")
    token = await core.propose(await repo.get(req.id), ApprovalKind.ALTERNATIVE, {"action": "alternative"},
                               proposed_by="owner")
    await approve(core, token)
    await pipeline(core, settings).tick()
    assert not delete.called
    assert any("DRY RUN: would remove the current download" in a for a in owner.alerts)


async def test_approval_handler_internal_error_is_bounded(settings, repo, router):
    configure(settings, dry_run=False)
    core, _owner = make_core(settings, repo)
    req = await new_movie(core, repo)
    tok = await repo.create_approval(req.id, ApprovalKind.RETRY, {"action": "retry"}, "h", proposed_by="owner",
                                     ttl_s=600)
    await repo.decide_approval(tok, ApprovalStatus.APPROVED, decided_by="owner:111")
    pl = pipeline(core, settings)
    calls_seen = {"n": 0}

    async def boom(_req, _appr):
        calls_seen["n"] += 1
        raise ValueError("unexpected")

    pl._apply_retry = boom  # type: ignore[method-assign]
    for _ in range(settings.max_retries + 2):
        await pl._process_approvals()
    assert calls_seen["n"] == settings.max_retries  # then consumed, never retried again
    assert await repo.kv_get(f"consumed:{tok}") == "1"
