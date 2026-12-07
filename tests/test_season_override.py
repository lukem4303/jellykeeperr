"""R7: a whole-season request whose season Jellyfin already partly has. The approval card says so, and after the pack
downloads, Sonarr's "not an upgrade" rejections are force-imported once so the pack replaces the existing episodes.

respx mocks every service; nothing touches the network.
"""

from __future__ import annotations

import json
import time

import httpx
import pytest
import respx
from pydantic import SecretStr

from jellybot.bots import render
from jellybot.db import RequestRow
from jellybot.models import ApprovalKind, MediaType, RequestSource
from jellybot.models import RequestState as S
from jellybot.services.base import ServiceError
from jellybot.services.jellyfin import JellyfinClient
from jellybot.services.qbittorrent import QbitClient
from jellybot.services.sonarr import SonarrClient
from jellybot.workers.monitor import R7_GRACE_S, MonitorWorker, r7_replaceable
from tests.pipeline_harness import (
    GB,
    configure,
    make_core,
    pipeline,
    prow,
    request_cards,
    wire_prowlarr,
)

FLASH_GORDON_TVDB = 81189
EXISTING = "Not an upgrade for existing episode file(s)"


class RecordingOwner:
    def __init__(self):
        self.alerts: list[str] = []
        self.cards: list[tuple[str, str, dict]] = []

    async def send_approval_card(self, req, kind, token, body):
        self.cards.append((kind.value, token, body))
        return 1

    async def send_alert(self, text, *, request=None):
        self.alerts.append(text)


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as r:
        yield r


def jellyfin_settings(settings) -> None:
    settings.jellyfin_url = "http://jf.test"
    settings.jellyfin_api_key = SecretStr("jf-key-123")


def aired_episodes(n: int = 10, season: int = 1) -> list[dict]:
    return [{"id": 500 + i, "seasonNumber": season, "episodeNumber": i, "airDateUtc": "2020-01-01T00:00:00Z",
             "episodeFileId": i} for i in range(1, n + 1)]


def wire_season_pack(router, *, jellyfin_status: int = 200) -> None:
    """Prowlarr finds the season pack; Sonarr knows the series (10 aired episodes); Jellyfin has series "jfs"."""
    wire_prowlarr(router, [prow("g-pack", title="Flash.Gordon.S01.1080p.WEB-DL.x265-GRP", tmdb=None, size=12 * GB,
                                seeders=90)])
    router.get(path="/api/v3/series/lookup").mock(return_value=httpx.Response(200, json=[
        {"title": "Flash Gordon", "year": 1954, "tvdbId": FLASH_GORDON_TVDB, "imdbId": None, "seasons": []}]))
    router.get(path="/api/v3/series").mock(return_value=httpx.Response(200, json=[{"id": 5, "tvdbId": FLASH_GORDON_TVDB}]))
    router.get(path="/api/v3/episode").mock(return_value=httpx.Response(200, json=aired_episodes(10)))
    router.get(path="/Items").mock(return_value=httpx.Response(jellyfin_status, json={"Items": [
        {"Id": "jfs", "Name": "Flash Gordon", "ProviderIds": {"Tvdb": str(FLASH_GORDON_TVDB)}}]}))


def jellyfin_has(router, numbers: list[int]) -> None:
    router.get(path="/Shows/jfs/Episodes").mock(return_value=httpx.Response(200, json={
        "TotalRecordCount": len(numbers), "Items": [{"IndexNumber": n, "ParentIndexNumber": 1} for n in numbers]}))


async def new_season(core, *, key="season-1"):
    res = await core.submit_request(source=RequestSource.DISCORD, idempotency_key=key, requester_id="u",
                                    requester_name="U", media_type=MediaType.TV, title="Flash Gordon", year=1954,
                                    season="season 1")
    assert res.ok and res.request.season == 1, res.message
    return res.request


# --- Jellyfin / Sonarr clients ------------------------------------------------------------------------


async def test_jellyfin_season_episode_numbers_are_sorted_unique_and_one_season(settings, router):
    jellyfin_settings(settings)
    route = router.get(path="/Shows/jfs/Episodes").mock(return_value=httpx.Response(200, json={"Items": [
        {"IndexNumber": 5, "ParentIndexNumber": 1}, {"IndexNumber": 1, "ParentIndexNumber": 1},
        {"IndexNumber": 2, "ParentIndexNumber": 1}, {"IndexNumber": 2, "ParentIndexNumber": 1},
        {"IndexNumber": 9, "ParentIndexNumber": 2}]}))
    jf = JellyfinClient(settings, retries=0)
    assert await jf.season_episode_numbers("jfs", 1) == [1, 2, 5]
    assert route.calls.last.request.url.params["isMissing"] == "false"
    assert route.calls.last.request.url.params["season"] == "1"


async def test_manual_import_candidates_query_the_download_and_series(settings, router):
    configure(settings, dry_run=False)
    route = router.get(path="/api/v3/manualimport").mock(return_value=httpx.Response(200, json=[{"path": "/d/x.mkv"}]))
    items = await SonarrClient(settings, retries=0).manual_import_candidates("ABC123", 5)
    assert items == [{"path": "/d/x.mkv"}]
    params = route.calls.last.request.url.params
    assert params["downloadId"] == "ABC123" and params["seriesId"] == "5" and params["filterExistingFiles"] == "false"


def candidate(ep_id: int, ep_num: int, *, season: int = 1, series: int = 5,
              rejections: tuple[str, ...] = (EXISTING,)) -> dict:
    """One Sonarr manual-import candidate (the fields used here)."""
    return {
        "path": f"/downloads/Flash.Gordon.S01E{ep_num:02d}.mkv", "folderName": "Flash.Gordon.S01",
        "series": {"id": series, "title": "Flash Gordon"}, "seasonNumber": season,
        "episodes": [{"id": ep_id, "seasonNumber": season, "episodeNumber": ep_num}],
        "quality": {"quality": {"id": 3, "name": "WEBDL-1080p"}, "revision": {"version": 1, "real": 0}},
        "languages": [{"id": 1, "name": "English"}], "releaseGroup": "GRP", "downloadId": "ABC123",
        "indexerFlags": 0, "releaseType": "seasonPack",
        "rejections": [{"reason": r, "type": "permanent"} for r in rejections],
    }


async def test_force_import_posts_a_manual_import_command_once_with_episode_ids(settings, router):
    configure(settings, dry_run=False)
    post = router.post(path="/api/v3/command").mock(return_value=httpx.Response(201, json={"id": 77}))
    cand = candidate(1001, 3)
    command_id = await SonarrClient(settings, retries=2).force_import([cand])
    assert command_id == 77
    body = json.loads(post.calls.last.request.content)
    assert body == {"name": "ManualImport", "importMode": "auto", "files": [{
        "path": "/downloads/Flash.Gordon.S01E03.mkv", "folderName": "Flash.Gordon.S01", "seriesId": 5, "episodeIds": [1001],
        "quality": cand["quality"], "languages": [{"id": 1, "name": "English"}], "releaseGroup": "GRP",
        "downloadId": "ABC123", "indexerFlags": 0, "releaseType": "seasonPack"}]}
    assert post.call_count == 1


async def test_force_import_is_never_retried(settings, router):
    """POST has an unknown outcome on a 5xx, so it must not run a second time even with retries configured."""
    configure(settings, dry_run=False)
    post = router.post(path="/api/v3/command").mock(return_value=httpx.Response(503, text="busy"))
    with pytest.raises(ServiceError):
        await SonarrClient(settings, retries=2).force_import([candidate(1001, 3)])
    assert post.call_count == 1


# --- selection rule --------------------------------------------------------------------------------------


def season_req(**kw) -> RequestRow:
    return RequestRow({"season": 1, "arr_id": 5, **kw})


@pytest.mark.parametrize("reason, expected", [
    ("Not an upgrade for existing episode file(s)", True),
    ("Existing file on disk is of equal or higher quality", True),
    ("Not a quality upgrade for existing episode file", True),
    ("Not a custom format upgrade for existing file", True),
    ("Same quality as the existing file", True),
    ("NOT AN UPGRADE FOR EXISTING EPISODE FILE(S)", True),
    ("Sample", False),
    ("Unknown episode", False),
    ("Parse error: could not parse the file name", False),
    ("File is too small", False),
    ("Wrong series", False),
])
def test_only_existing_file_rejections_are_replaceable(reason, expected):
    assert r7_replaceable(candidate(1001, 3, rejections=(reason,)), season_req()) is expected


@pytest.mark.parametrize("item, why", [
    (candidate(1001, 3, rejections=(EXISTING, "Sample")), "a mixed set of rejections"),
    (candidate(1001, 3, rejections=()), "no rejection at all"),
    (candidate(1001, 3, season=2), "an episode of another season"),
    (candidate(1001, 3, series=9), "another series"),
    ({**candidate(1001, 3), "episodes": []}, "no episode"),
    ({**candidate(1001, 3), "episodes": [{"seasonNumber": 1, "episodeNumber": 3}]}, "an episode without an id"),
])
def test_a_candidate_outside_the_rule_is_never_replaced(item, why):
    assert r7_replaceable(item, season_req()) is False, why


# --- approval card ----------------------------------------------------------------------------------------


async def test_card_names_the_episodes_jellyfin_already_has(settings, repo, router):
    configure(settings, dry_run=False)
    jellyfin_settings(settings)
    wire_season_pack(router)
    jellyfin_has(router, [1, 2, 5])
    core, owner = make_core(settings, repo)
    req = await new_season(core)
    pl = pipeline(core, settings)
    pl.jellyfin = JellyfinClient(settings, retries=0)
    await pl.tick()

    (_, body), = request_cards(owner)
    assert body["existing_episodes"] == {"season": 1, "present": [1, 2, 5], "expected": 10}
    assert json.loads(await repo.kv_get(f"existing_episodes:{req.id}")) == [1, 2, 5]
    card = render.tg_card_html(await repo.get(req.id), ApprovalKind.REQUEST, body)
    assert ("📺 Jellyfin already has 3/10 episodes of S01 (E01, E02, E05) — approving replaces them with this pack"
            in card)


async def test_card_line_is_omitted_when_jellyfin_has_no_episodes(settings, repo, router):
    configure(settings, dry_run=False)
    jellyfin_settings(settings)
    wire_season_pack(router)
    jellyfin_has(router, [])
    core, owner = make_core(settings, repo)
    req = await new_season(core)
    pl = pipeline(core, settings)
    pl.jellyfin = JellyfinClient(settings, retries=0)
    await pl.tick()

    (_, body), = request_cards(owner)
    assert "existing_episodes" not in body
    assert await repo.kv_get(f"existing_episodes:{req.id}") == ""
    assert "Jellyfin already has" not in render.tg_card_html(await repo.get(req.id), ApprovalKind.REQUEST, body)


async def test_card_line_is_omitted_on_a_jellyfin_error_and_the_card_is_still_sent(settings, repo, router):
    configure(settings, dry_run=False)
    jellyfin_settings(settings)
    wire_season_pack(router, jellyfin_status=500)
    core, owner = make_core(settings, repo)
    req = await new_season(core)
    pl = pipeline(core, settings)
    pl.jellyfin = JellyfinClient(settings, retries=0)
    await pl.tick()

    (_, body), = request_cards(owner)
    assert "existing_episodes" not in body
    assert await repo.kv_get(f"existing_episodes:{req.id}") == ""
    assert (await repo.get(req.id)).state == S.AWAITING_APPROVAL.value


async def test_a_single_episode_request_gets_no_season_card_line(settings, repo, router):
    configure(settings, dry_run=False)
    wire_prowlarr(router, [prow("g-ep5", title="Flash.Gordon.S01E05.1080p.WEB-DL.x265-GRP", tmdb=None)])
    router.get(path="/api/v3/series/lookup").mock(return_value=httpx.Response(200, json=[
        {"title": "Flash Gordon", "year": 1954, "tvdbId": FLASH_GORDON_TVDB, "imdbId": None, "seasons": []}]))
    core, owner = make_core(settings, repo)
    res = await core.submit_request(source=RequestSource.DISCORD, idempotency_key="ep5", requester_id="u",
                                    requester_name="U", media_type=MediaType.TV, title="Flash Gordon", year=1954,
                                    season="s01", episode="e05")
    assert res.ok
    await pipeline(core, settings).tick()  # no Jellyfin client: the episode card never asks it
    (_, body), = request_cards(owner)
    assert "existing_episodes" not in body
    assert await repo.kv_get(f"existing_episodes:{res.request.id}") is None


def test_the_card_line_lists_at_most_ten_numbers_then_an_ellipsis():
    line = render._existing_episodes_line({"season": 1, "present": list(range(1, 13)), "expected": 12})
    assert line == ("📺 Jellyfin already has 12/12 episodes of S01 (E01, E02, E03, E04, E05, E06, E07, E08, E09, E10, …)"
                    " — approving replaces them with this pack")
    assert "E11" not in line


def test_the_card_line_omits_the_total_when_the_expected_count_is_unknown():
    assert render._existing_episodes_line({"season": 2, "present": [3], "expected": None}) == (
        "📺 Jellyfin already has 1 episodes of S02 (E03) — approving replaces them with this pack")
    assert render._existing_episodes_line({"season": 2, "present": []}) == ""
    assert render._existing_episodes_line(None) == ""


# --- monitor: R7 gates and the forced import --------------------------------------------------------------


def monitor_for(settings, core) -> MonitorWorker:
    return MonitorWorker(core, None, SonarrClient(settings, retries=0), QbitClient(settings, retries=0),
                         JellyfinClient(settings, retries=0))


async def season_in_import(repo, *, existing=(1, 2, 5), media=MediaType.TV, episode=None, season=1):
    """A TV season request that has downloaded and is in the *arr queue, with `existing` on the card."""
    req = await repo.create(source=RequestSource.DISCORD, idempotency_key=f"r7-{time.time_ns()}", requester_id="u",
                            requester_name="U", media_type=media, title="Flash Gordon", year=1954,
                            season=season, episode=episode)
    cur = S.RESOLVING
    for target in (S.SEARCHING, S.AWAITING_APPROVAL, S.GRABBING, S.QUEUED, S.DOWNLOADING):
        await repo.transition(req.id, target, actor="test", expect=cur)
        cur = target
    await repo.update_fields(req.id, tvdb_id=FLASH_GORDON_TVDB, arr_id=5, canonical_title="Flash Gordon", download_id="ABC123",
                             progress=0.5)
    if existing is not None:
        await repo.kv_set(f"existing_episodes:{req.id}", json.dumps(list(existing)))
    return await repo.get(req.id)


def queue(tracked: str, *, sizeleft: int = 0) -> list[dict]:
    return [{"id": 56, "downloadId": "abc123", "title": "Flash Gordon", "status": "completed" if sizeleft == 0 else
             "downloading", "trackedDownloadState": tracked, "trackedDownloadStatus": "ok", "size": 100,
             "sizeleft": sizeleft, "timeleft": "00:10:00", "statusMessages": []}]


def wire_import(router, *, tracked: str = "importBlocked", sizeleft: int = 0, candidates=()) -> dict:
    """Queue, torrents, Sonarr episodes/files (all 10 on disk), Jellyfin (all 10 listed) and manual import."""
    routes = {
        "queue": router.get(path="/api/v3/queue/details").mock(return_value=httpx.Response(
            200, json=queue(tracked, sizeleft=sizeleft))),
        "torrents": router.get(path="/api/v2/torrents/info").mock(return_value=httpx.Response(200, json=[])),
        "episodes": router.get(path="/api/v3/episode").mock(return_value=httpx.Response(200, json=aired_episodes(10))),
        "files": router.get(path="/api/v3/episodefile").mock(return_value=httpx.Response(200, json=[
            {"id": i, "path": f"/tv/Flash Gordon/S01E{i:02d}.mkv"} for i in range(1, 11)])),
        "items": router.get(path="/Items").mock(return_value=httpx.Response(200, json={"Items": [
            {"Id": "jfs", "Name": "Flash Gordon", "ProviderIds": {"Tvdb": str(FLASH_GORDON_TVDB)}}]})),
        "jellyfin": router.get(path="/Shows/jfs/Episodes").mock(return_value=httpx.Response(200, json={
            "TotalRecordCount": 10, "Items": [{"IndexNumber": n, "ParentIndexNumber": 1} for n in range(1, 11)]})),
        "manual": router.get(path="/api/v3/manualimport").mock(return_value=httpx.Response(200, json=list(candidates))),
        "command": router.post(path="/api/v3/command").mock(return_value=httpx.Response(201, json={"id": 77})),
    }
    return routes


async def age(repo, req, seconds: float = R7_GRACE_S + 1) -> None:
    await repo.kv_set(f"download_complete_at:{req.id}", str(time.time() - seconds))


async def test_nothing_is_forced_before_the_grace_period_and_the_request_waits(settings, repo, router):
    configure(settings, dry_run=False)
    jellyfin_settings(settings)
    routes = wire_import(router, candidates=[candidate(1001, 1)])
    core, _ = make_core(settings, repo)
    core.owner = RecordingOwner()
    req = await season_in_import(repo)
    mon = monitor_for(settings, core)
    await mon.tick()
    await mon.tick()
    row = await repo.get(req.id)
    assert row.state == S.IMPORTING.value  # every episode is on disk and listed, yet the pack must replace first
    assert routes["manual"].call_count == 0 and routes["command"].call_count == 0
    assert await repo.kv_get(f"override_done:{req.id}") is None
    assert core.owner.alerts == []


async def test_nothing_is_forced_while_the_download_is_still_running(settings, repo, router):
    configure(settings, dry_run=False)
    jellyfin_settings(settings)
    routes = wire_import(router, tracked="downloading", sizeleft=50)
    core, _ = make_core(settings, repo)
    core.owner = RecordingOwner()
    req = await season_in_import(repo)
    await age(repo, req)
    await monitor_for(settings, core).tick()
    assert routes["manual"].call_count == 0 and routes["command"].call_count == 0
    assert await repo.kv_get(f"override_done:{req.id}") is None
    assert (await repo.get(req.id)).state == S.DOWNLOADING.value


async def test_nothing_is_forced_before_sonarr_has_run_its_own_import_pass(settings, repo, router):
    configure(settings, dry_run=False)
    jellyfin_settings(settings)
    routes = wire_import(router, tracked="importing")
    core, _ = make_core(settings, repo)
    core.owner = RecordingOwner()
    req = await season_in_import(repo)
    await age(repo, req)
    await monitor_for(settings, core).tick()
    assert routes["manual"].call_count == 0 and routes["command"].call_count == 0
    assert (await repo.get(req.id)).state == S.IMPORTING.value


async def test_only_existing_file_rejections_are_forced_and_the_owner_is_told(settings, repo, router):
    configure(settings, dry_run=False)
    jellyfin_settings(settings)
    cands = [
        candidate(1001, 1),                                              # existing file: replace
        candidate(1002, 2, rejections=("Existing file on disk is of equal or higher quality",)),  # replace
        candidate(1003, 3, rejections=("Sample",)),                      # never forced
        candidate(1004, 4, rejections=(EXISTING, "Sample")),             # mixed: never forced
        candidate(1005, 5, season=2, rejections=(EXISTING,)),            # another season: never forced
    ]
    routes = wire_import(router, candidates=cands)
    core, _ = make_core(settings, repo)
    core.owner = RecordingOwner()
    req = await season_in_import(repo)
    await age(repo, req)
    mon = monitor_for(settings, core)
    await mon.tick()

    body = json.loads(routes["command"].calls.last.request.content)
    assert body["name"] == "ManualImport" and body["importMode"] == "auto"
    assert [f["episodeIds"] for f in body["files"]] == [[1001], [1002]]
    assert all(f["downloadId"] == "ABC123" and f["seriesId"] == 5 for f in body["files"])
    assert await repo.kv_get(f"override_done:{req.id}") == "77"
    text = ("♻️ R7 Flash Gordon S01: replaced 2 existing episodes with the approved pack "
            "(old files deleted by Sonarr).")
    assert core.owner.alerts == [text]
    assert (await repo.get(req.id)).state == S.IMPORTING.value  # held for this tick; completion comes later


async def test_the_override_runs_only_once(settings, repo, router):
    configure(settings, dry_run=False)
    jellyfin_settings(settings)
    routes = wire_import(router, candidates=[candidate(1001, 1)])
    core, _ = make_core(settings, repo)
    core.owner = RecordingOwner()
    req = await season_in_import(repo)
    await age(repo, req)
    mon = monitor_for(settings, core)
    await mon.tick()
    await mon.tick()
    await mon.tick()
    assert routes["command"].call_count == 1
    assert routes["manual"].call_count == 1
    assert len([a for a in core.owner.alerts if "R7" in a]) == 1


async def test_when_nothing_is_replaceable_the_request_completes_without_forcing(settings, repo, router):
    configure(settings, dry_run=False)
    jellyfin_settings(settings)
    routes = wire_import(router, candidates=[candidate(1003, 3, rejections=("Sample",))])
    core, _ = make_core(settings, repo)
    core.owner = RecordingOwner()
    req = await season_in_import(repo)
    await age(repo, req)
    await monitor_for(settings, core).tick()
    assert routes["command"].call_count == 0
    assert await repo.kv_get(f"override_done:{req.id}") == "none"
    assert core.owner.alerts == []
    await monitor_for(settings, core).tick()
    row = await repo.get(req.id)
    assert row.state == S.CHECKING_SUBTITLES.value  # the blocked sample is not needed; the library is complete


@pytest.mark.parametrize("failing", ["manual", "command"])
async def test_a_failed_replacement_alerts_once_and_the_request_still_completes(settings, repo, router, failing):
    configure(settings, dry_run=False)
    jellyfin_settings(settings)
    routes = wire_import(router, candidates=[candidate(1001, 1)])
    routes[failing].mock(return_value=httpx.Response(500, text="boom"))
    core, _ = make_core(settings, repo)
    core.owner = RecordingOwner()
    req = await season_in_import(repo)
    await age(repo, req)
    mon = monitor_for(settings, core)
    await mon.tick()
    assert await repo.kv_get(f"override_done:{req.id}") == "failed"
    assert core.owner.alerts == ["⚠️ R7: couldn't replace existing episodes (http_500); the pack's other episodes imported normally"]
    await mon.tick()
    await mon.tick()
    assert len([a for a in core.owner.alerts if "R7" in a]) == 1
    assert (await repo.get(req.id)).state == S.CHECKING_SUBTITLES.value
    assert routes["command"].call_count == (1 if failing == "command" else 0)


async def test_movies_and_single_episodes_are_untouched(settings, repo, router):
    configure(settings, dry_run=False)
    jellyfin_settings(settings)
    routes = wire_import(router, candidates=[candidate(1001, 1)])
    core, _ = make_core(settings, repo)
    core.owner = RecordingOwner()
    episode = await season_in_import(repo, episode=5)
    await age(repo, episode)
    await monitor_for(settings, core).tick()
    assert await repo.kv_get(f"override_done:{episode.id}") is None
    assert routes["manual"].call_count == 0 and routes["command"].call_count == 0
    assert (await repo.get(episode.id)).state == S.IMPORTING.value  # the pre-existing behaviour: blocked, reported

    movie = await repo.create(source=RequestSource.DISCORD, idempotency_key="movie-r7", requester_id="u",
                              requester_name="U", media_type=MediaType.MOVIE, title="Nosferatu", year=1922, season=None)
    await repo.update_fields(movie.id, arr_id=7, tmdb_id=438631, download_id="ABC123", progress=0.5)
    await repo.kv_set(f"existing_episodes:{movie.id}", json.dumps([1]))
    await repo.kv_set(f"download_complete_at:{movie.id}", str(time.time() - 3600))
    assert await monitor_for(settings, core)._season_hold(movie, None, 1.0, time.time()) is False
    assert routes["manual"].call_count == 0 and routes["command"].call_count == 0


async def test_a_completed_season_without_existing_episodes_is_not_affected(settings, repo, router):
    configure(settings, dry_run=False)
    jellyfin_settings(settings)
    routes = wire_import(router, candidates=[candidate(1001, 1)])
    core, _ = make_core(settings, repo)
    core.owner = RecordingOwner()
    req = await season_in_import(repo, existing=None)
    routes["queue"].mock(return_value=httpx.Response(200, json=queue("imported")))
    await age(repo, req)
    await monitor_for(settings, core).tick()
    assert routes["manual"].call_count == 0
    assert (await repo.get(req.id)).state == S.CHECKING_SUBTITLES.value
