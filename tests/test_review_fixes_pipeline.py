"""Security/QA review fixes in the pipeline (F-02, F-03, F-04, F-07, F-10, F-16, F-19), adapted to the search-first
flow: every grab happens in GRABBING after an owner approval. Each test reproduces a review probe.
respx-mocked *arr; no network.
"""

from __future__ import annotations

import json
import time

import httpx
import pytest
import respx

from jellybot.core import Core
from jellybot.models import ApprovalKind, Availability
from jellybot.models import RequestState as S
from jellybot.services.radarr import GRAB_WINDOW_S
from tests.pipeline_harness import (
    approve,
    arr_release,
    calls,
    configure,
    grabbed,
    new_movie,
    pipeline,
    prow,
    request_cards,
    wire_prowlarr,
    wire_radarr,
)

QUEUE_REC = {"id": 55, "downloadId": "ABC123", "title": "Nosferatu", "status": "downloading",
             "trackedDownloadState": "downloading", "size": 100, "sizeleft": 80}


class FakeAvail:
    state = Availability.ONLINE

    def summary(self):
        return {}


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as r:
        yield r


@pytest.fixture
def core(settings, repo):
    c = Core(settings, repo, FakeAvail())
    c.set_callback_secret(b"s" * 32)
    from tests.pipeline_harness import FakeOwner

    c.owner = FakeOwner()
    return c


def posts(router) -> list[dict]:
    return [json.loads(c.request.content) for c in calls(router, "POST", "/api/v3/release")]


async def approved_request(settings, repo, core, router, *, releases=None, prowlarr=None, history=None):
    """Search, approve the first card, and return (request, pipeline).

    Routes are registered here, so a test that needs a different mock must register it AFTER this call
    (respx: the later registration of the same route wins)."""
    wire_prowlarr(router, prowlarr or [prow("g1")])
    wire_radarr(router, releases if releases is not None else [arr_release("g1")], history=history)
    req = await new_movie(core, repo)
    pl = pipeline(core, settings)
    await pl.tick()
    (token, _body), = request_cards(core.owner)
    await approve(core, token)
    return req, pl


# --- F-04: unknown grab outcome -------------------------------------------------------------------------

@pytest.mark.parametrize("failure", ["timeout", "http_503"])
async def test_probe_e_unknown_grab_outcome_is_polled_and_never_reposted(settings, repo, core, router, failure):
    configure(settings, dry_run=False)
    post_calls = {"n": 0}

    def post_release(request):
        post_calls["n"] += 1
        if post_calls["n"] > 1:
            return httpx.Response(200, json={})  # a second POST would be the duplicate grab
        if failure == "timeout":
            raise httpx.ReadTimeout("slow indexer")
        return httpx.Response(503, json={"message": "boom"})

    req, pl = await approved_request(settings, repo, core, router)
    router.post(path="/api/v3/release").mock(side_effect=post_release)
    hist = router.get(path="/api/v3/history/movie").mock(return_value=httpx.Response(200, json=[]))

    await pl.tick()
    row = await repo.get(req.id)
    assert post_calls["n"] == 1
    assert row.state == S.GRABBING.value and row.release_guid == "g1"
    assert await repo.kv_get(f"grab_pending:{req.id}")

    for _ in range(3):  # the window is open: history only
        await pl.tick()
    assert post_calls["n"] == 1

    hist.mock(return_value=httpx.Response(200, json=[grabbed("g1")]))
    await pl.tick()
    row = await repo.get(req.id)
    assert row.state == S.QUEUED.value and row.download_id == "ABC123"
    assert post_calls["n"] == 1
    assert await repo.kv_get(f"grab_pending:{req.id}") in (None, "")


async def test_grab_window_expiry_excludes_uncertain_release_and_reproposes_never_grabs_another(
        settings, repo, core, router):
    """After the window passes with no history, the uncertain release is never POSTed again (it may have been
    accepted with lagging history). The search runs again and the owner is asked; nothing else is grabbed."""
    configure(settings, dry_run=False)
    posted: list[str] = []

    def post_release(request):
        posted.append(json.loads(request.content)["guid"])
        raise httpx.ReadTimeout("slow indexer")

    req, pl = await approved_request(settings, repo, core, router, prowlarr=[prow("g1"), prow("g2", size=3 * 1024**3)],
                                    releases=[arr_release("g1"), arr_release("g2", size=3 * 1024**3)])
    router.post(path="/api/v3/release").mock(side_effect=post_release)
    await pl.tick()
    assert posted == ["g1"]

    await repo.kv_set(f"grab_pending:{req.id}", str(time.time() - GRAB_WINDOW_S - 1))
    await pl.tick()
    assert posted == ["g1"]  # no second POST, and no other release grabbed
    assert "g1" in json.loads(await repo.kv_get(f"excluded:{req.id}"))
    row = await repo.get(req.id)
    assert row.state == S.AWAITING_APPROVAL.value and row.release_guid is None
    assert request_cards(core.owner)[-1][1]["release"]["guid"] == "g2"  # offered for approval, not grabbed


async def test_definitive_4xx_on_grab_is_not_an_unknown_outcome_and_reproposes(settings, repo, core, router):
    configure(settings, dry_run=False)
    req, pl = await approved_request(settings, repo, core, router)
    router.post(path="/api/v3/release").mock(return_value=httpx.Response(400, json={"message": "no"}))
    await pl.tick()
    assert await repo.kv_get(f"grab_pending:{req.id}") in (None, "")
    row = await repo.get(req.id)
    # refused: never grabbed again; the only candidate is now excluded, so nothing is offered (exception state)
    assert row.state == S.AWAITING_EXCEPTION.value
    assert "g1" in json.loads(await repo.kv_get(f"excluded:{req.id}"))
    assert any("refused it" in a for a in core.owner.alerts)


# --- F-02: owner cancel while the grab is in flight -----------------------------------------------------

async def test_probe_a_owner_cancel_during_grab_window_removes_the_grab(settings, repo, core, router):
    configure(settings, dry_run=False)
    req, pl = await approved_request(settings, repo, core, router, history=[grabbed("g1")])
    queue = router.get(path="/api/v3/queue/details").mock(return_value=httpx.Response(200, json=[QUEUE_REC]))
    delete = router.delete(path="/api/v3/queue/55").mock(return_value=httpx.Response(200))
    poll = pl._poll_grab

    async def cancel_during_poll(row, guid):
        await repo.transition(row.id, S.CANCELLED, actor="owner:111", expect=S.GRABBING)
        return await poll(row, guid)

    pl._poll_grab = cancel_during_poll
    await pl.tick()

    assert len(posts(router)) == 1
    assert (await repo.get(req.id)).state == S.CANCELLED.value
    assert queue.called
    assert delete.call_count == 1
    assert delete.calls.last.request.url.params["blocklist"] == "false"
    assert await repo.kv_get(f"removed:{req.id}") == "1"


async def test_cancel_before_the_post_stops_the_grab(settings, repo, core, router):
    configure(settings, dry_run=False)
    wire_prowlarr(router, [prow("g1")])
    wire_radarr(router, [arr_release("g1")])
    req, pl = await approved_request(settings, repo, core, router)
    original = pl._grab

    async def cancel_then_grab(row, cand, *, expect):
        await repo.transition(row.id, S.CANCELLED, actor="owner:111", expect=expect)
        return await original(row, cand, expect=expect)

    pl._grab = cancel_then_grab
    await pl.tick()
    assert posts(router) == []
    assert (await repo.get(req.id)).state == S.CANCELLED.value


# --- F-03: alternative before the grab is correlated -----------------------------------------------------

async def _propose_alternative(core, repo, req) -> str:
    return await core.propose(await repo.get(req.id), ApprovalKind.ALTERNATIVE, {"action": "alternative"},
                              proposed_by="owner")


async def test_probe_b_alternative_on_untracked_grab_does_not_search_again(settings, repo, core, router):
    configure(settings, dry_run=False)
    wire_prowlarr(router, [prow("g1")])
    wire_radarr(router, [arr_release("g1")])  # history stays empty: the grab is not correlated
    req, pl = await approved_request(settings, repo, core, router)
    await pl.tick()
    assert len(posts(router)) == 1
    assert (await repo.get(req.id)).download_id is None

    token = await _propose_alternative(core, repo, await repo.get(req.id))
    await approve(core, token)
    await pl.tick()

    assert len(posts(router)) == 1  # no second release is grabbed
    row = await repo.get(req.id)
    assert row.state == S.QUEUED.value and row.release_guid == "g1"
    assert any("the current download is not tracked yet; try again in a minute" in a for a in core.owner.alerts)
    assert await repo.kv_get(f"consumed:{token}") == "1"


async def test_alternative_resolves_untracked_grab_via_history_then_removes_it(settings, repo, core, router):
    configure(settings, dry_run=False)
    wire_prowlarr(router, [prow("g1")])
    wire_radarr(router, [arr_release("g1")])
    hist = router.get(path="/api/v3/history/movie").mock(return_value=httpx.Response(200, json=[]))
    router.get(path="/api/v3/queue/details").mock(return_value=httpx.Response(200, json=[QUEUE_REC]))
    delete = router.delete(path="/api/v3/queue/55").mock(return_value=httpx.Response(200))
    req, pl = await approved_request(settings, repo, core, router)
    await pl.tick()

    hist.mock(return_value=httpx.Response(200, json=[grabbed("g1")]))
    token = await _propose_alternative(core, repo, await repo.get(req.id))
    await approve(core, token)
    await pl.tick()

    assert delete.call_count == 1
    assert delete.calls.last.request.url.params["blocklist"] == "true"
    assert len(posts(router)) == 1  # the excluded guid is never grabbed again
    assert (await repo.get(req.id)).state == S.AWAITING_EXCEPTION.value


# --- F-10: dry-run never adds to the *arr ----------------------------------------------------------------

async def test_probe_c_dry_run_never_adds_a_title_missing_from_the_library(settings, repo, core, router):
    configure(settings, dry_run=True)
    req, pl = await approved_request(settings, repo, core, router)  # GET /api/v3/movie -> []: not in the library
    grab = router.post(path="/api/v3/release")
    await pl.tick()

    assert calls(router, "POST", "/api/v3/movie") == []
    assert not grab.called
    row = await repo.get(req.id)
    assert row.state == S.FAILED.value and row.error_code == "dry_run"
    assert any(a.startswith("DRY RUN: would add Nosferatu (unmonitored) and grab Nosferatu.1922.1080p") for a in core.owner.alerts)


# --- F-07: repeated internal errors are bounded ----------------------------------------------------------

async def test_probe_f_malformed_add_response_fails_after_max_retries(settings, repo, core, router):
    configure(settings, dry_run=False)
    settings.max_retries = 3
    req, pl = await approved_request(settings, repo, core, router)
    grab = router.post(path="/api/v3/release").mock(return_value=httpx.Response(200, json={}))
    router.post(path="/api/v3/movie").mock(return_value=httpx.Response(201, json={"id": "not-a-number"}))

    await pl.tick()
    await pl.tick()
    assert (await repo.get(req.id)).state == S.GRABBING.value  # still counting, not yet terminal
    await pl.tick()

    row = await repo.get(req.id)
    assert row.state == S.FAILED.value and row.error_code == "internal_error"
    assert not grab.called
    internal = [a for a in core.owner.alerts if "internal error" in a]
    assert len(internal) == 1
    await pl.tick()
    assert len([a for a in core.owner.alerts if "internal error" in a]) == 1


# --- F-16: a pre-existing monitored title ----------------------------------------------------------------

async def test_reused_monitored_title_is_alerted_once_and_left_unchanged(settings, repo, core, router):
    configure(settings, dry_run=False)
    req, pl = await approved_request(settings, repo, core, router)
    router.get(path="/api/v3/movie").mock(return_value=httpx.Response(200, json=[
        {"id": 7, "tmdbId": 438631, "title": "Nosferatu", "monitored": True}]))
    await pl.tick()
    await pl.tick()

    assert calls(router, "POST", "/api/v3/movie") == []  # reused, never modified or re-added
    assert (await repo.get(req.id)).arr_id == 7
    expected = f"{req.public_id}: Nosferatu is already monitored in Radarr — its own RSS may grab outside Jellykeeperr's policy."
    assert [a for a in core.owner.alerts if "already monitored" in a] == [expected]


# --- F-19: approval work honours the backoff ---------------------------------------------------------------

async def test_backing_off_request_waits_until_the_backoff_passes(settings, repo, core, router):
    configure(settings, dry_run=False)
    wire_prowlarr(router, [prow("g1")])
    wire_radarr(router, [arr_release("g1")])
    req, pl = await approved_request(settings, repo, core, router)

    releases = router.get(path="/api/v3/release").mock(return_value=httpx.Response(503, json={}))
    base = releases.call_count  # the route handle is shared with earlier registrations: count deltas
    await pl.tick()  # the approved grab fails at the arr search step: the request backs off
    assert releases.call_count == base + 1
    assert pl._not_before[req.id] > time.time()

    await pl.tick()  # still backing off: nothing is attempted
    assert releases.call_count == base + 1
    assert posts(router) == []

    pl._not_before.clear()  # backoff over: the approved release is grabbed
    releases.mock(return_value=httpx.Response(200, json=[arr_release("g1")]))
    await pl.tick()
    assert releases.call_count == base + 2
    assert posts(router) == [{"guid": "g1", "indexerId": 1}]
    assert (await repo.get(req.id)).state == S.QUEUED.value
