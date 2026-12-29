"""MonitorWorker: progress, stall, import verification, restart adoption, cancel removal. respx-mocked."""

from __future__ import annotations

import time

import httpx
import pytest
import respx
from pydantic import SecretStr

from jellybot.core import Core
from jellybot.models import Availability, MediaType, RequestSource
from jellybot.models import RequestState as S
from jellybot.services.jellyfin import JellyfinClient
from jellybot.services.qbittorrent import QbitClient
from jellybot.services.radarr import RadarrClient
from jellybot.services.sonarr import SonarrClient
from jellybot.workers.monitor import MonitorWorker

TMDB_NOSFERATU = 438631


class FakeAvail:
    state = Availability.ONLINE

    def summary(self):
        return {}


class FakeOwner:
    async def send_approval_card(self, req, kind, token, body):
        return 1

    async def send_alert(self, text, *, request=None):
        pass


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as r:
        yield r


@pytest.fixture
def core(settings, repo):
    c = Core(settings, repo, FakeAvail())
    c.set_callback_secret(b"s" * 32)
    c.owner = FakeOwner()
    return c


def configure(settings, *, dry_run: bool = False) -> None:
    settings.dry_run = dry_run
    settings.radarr_url = "http://radarr.test"
    settings.radarr_api_key = SecretStr("radarr-key-123")
    settings.sonarr_url = "http://sonarr.test"
    settings.sonarr_api_key = SecretStr("sonarr-key-123")
    settings.qbit_url = "http://qbit.test"
    settings.qbit_username = ""  # API-key mode: no login round trip
    settings.qbit_password = SecretStr("qbit-key-123")
    settings.jellyfin_url = "http://jf.test"
    settings.jellyfin_api_key = SecretStr("jf-key-123")
    settings.stall_timeout_s = 60
    settings.import_timeout_s = 3600


def monitor(core, settings) -> MonitorWorker:
    return MonitorWorker(
        core,
        RadarrClient(settings, retries=0),
        SonarrClient(settings, retries=0),
        QbitClient(settings, retries=0),
        JellyfinClient(settings, retries=0),
    )


async def make(repo, media: MediaType, path: list[S], **fields):
    """Create a request and walk it through `path` (legal transitions only)."""
    req = await repo.create(
        source=RequestSource.DISCORD, idempotency_key=f"m-{time.time_ns()}", requester_id="u", requester_name="U",
        media_type=media, title="Nosferatu" if media is MediaType.MOVIE else "Flash Gordon", year=1922 if media is MediaType.MOVIE
        else None, season=None if media is MediaType.MOVIE else 1,
    )
    cur = S.RESOLVING  # requests are created in RESOLVING
    for target in path:
        await repo.transition(req.id, target, actor="test", expect=cur)
        cur = target
    if fields:
        await repo.update_fields(req.id, **fields)
    return await repo.get(req.id)


MOVIE_PATH = [S.SEARCHING, S.AWAITING_APPROVAL, S.GRABBING, S.QUEUED]
MOVIE_FIELDS = {"tmdb_id": TMDB_NOSFERATU, "arr_id": 7, "canonical_title": "Nosferatu", "year": 1922, "download_id": "ABC123",
                    "release_guid": "g1", "release_indexer_id": 1}


def queue_item(*, tracked="downloading", status="downloading", sizeleft=80, size=100, dl="abc123", rec_id=55,
               messages=None):
    return {"id": rec_id, "downloadId": dl, "title": "Nosferatu", "status": status, "trackedDownloadState": tracked,
            "trackedDownloadStatus": "ok", "size": size, "sizeleft": sizeleft, "timeleft": "00:10:00",
            "statusMessages": messages or []}


def torrent(progress: float, state: str = "downloading", eta: int = 600):
    return {"hash": "abc123", "progress": progress, "eta": eta, "state": state, "num_seeds": 3,
            "amount_left": 10, "dlspeed": 1000}


async def event_count(repo, code: str) -> int:
    cur = await repo.conn.execute("SELECT COUNT(*) FROM events WHERE code=?", (code,))
    return (await cur.fetchone())[0]


async def test_progress_moves_queued_to_downloading_and_records_eta(settings, repo, core, router):
    configure(settings)
    router.get(path="/api/v3/queue/details").mock(return_value=httpx.Response(200, json=[queue_item(sizeleft=80)]))
    router.get(path="/api/v2/torrents/info").mock(return_value=httpx.Response(200, json=[torrent(0.2)]))
    started = time.time() - 5
    req = await make(repo, MediaType.MOVIE, MOVIE_PATH, **MOVIE_FIELDS, progress=0.0, last_progress_at=started)
    await monitor(core, settings).tick()
    row = await repo.get(req.id)
    assert row.state == S.DOWNLOADING.value
    assert row.progress == pytest.approx(0.2)
    assert row.eta_seconds == 600
    assert row.last_progress_at > started


async def test_no_progress_for_stall_timeout_goes_stalled_with_one_event_across_ticks(settings, repo, core, router):
    configure(settings)
    router.get(path="/api/v3/queue/details").mock(return_value=httpx.Response(200, json=[queue_item()]))
    router.get(path="/api/v2/torrents/info").mock(return_value=httpx.Response(200, json=[torrent(0.2)]))
    req = await make(repo, MediaType.MOVIE, MOVIE_PATH + [S.DOWNLOADING], **MOVIE_FIELDS, progress=0.2,
                     last_progress_at=time.time() - 120)
    mon = monitor(core, settings)
    await mon.tick()
    assert (await repo.get(req.id)).state == S.STALLED.value
    await mon.tick()
    await mon.tick()
    assert (await repo.get(req.id)).state == S.STALLED.value
    assert await event_count(repo, "DOWNLOAD_STALLED") == 1


async def test_progress_resumes_stalled_to_downloading(settings, repo, core, router):
    configure(settings)
    router.get(path="/api/v3/queue/details").mock(return_value=httpx.Response(200, json=[queue_item()]))
    router.get(path="/api/v2/torrents/info").mock(return_value=httpx.Response(200, json=[torrent(0.35)]))
    req = await make(repo, MediaType.MOVIE, MOVIE_PATH + [S.DOWNLOADING, S.STALLED], **MOVIE_FIELDS, progress=0.2,
                     last_progress_at=time.time() - 120)
    await monitor(core, settings).tick()
    row = await repo.get(req.id)
    assert row.state == S.DOWNLOADING.value and row.progress == pytest.approx(0.35)


async def test_import_verified_by_jellyfin_moves_to_checking_subtitles(settings, repo, core, router):
    configure(settings)
    router.get(path="/api/v3/queue/details").mock(return_value=httpx.Response(200, json=[
        queue_item(tracked="importPending", status="completed", sizeleft=0)]))
    router.get(path="/api/v2/torrents/info").mock(return_value=httpx.Response(200, json=[]))
    router.get(path="/api/v3/moviefile").mock(return_value=httpx.Response(200, json=[
        {"id": 9, "path": "/movies/Nosferatu (1922)/Nosferatu.mkv"}]))
    router.get(path="/Items").mock(return_value=httpx.Response(200, json={"Items": [
        {"Id": "jf1", "Name": "Nosferatu", "ProductionYear": 1922, "ProviderIds": {"Tmdb": str(TMDB_NOSFERATU)}}]}))
    req = await make(repo, MediaType.MOVIE, MOVIE_PATH + [S.DOWNLOADING], **MOVIE_FIELDS, progress=0.9)
    await monitor(core, settings).tick()
    assert (await repo.get(req.id)).state == S.CHECKING_SUBTITLES.value


async def test_import_not_yet_in_jellyfin_stays_importing_then_emits_once_after_timeout(settings, repo, core, router):
    configure(settings)
    settings.import_timeout_s = 0
    router.get(path="/api/v3/queue/details").mock(return_value=httpx.Response(200, json=[
        queue_item(tracked="importing", status="completed", sizeleft=0)]))
    router.get(path="/api/v2/torrents/info").mock(return_value=httpx.Response(200, json=[]))
    router.get(path="/api/v3/moviefile").mock(return_value=httpx.Response(200, json=[
        {"id": 9, "path": "/movies/Nosferatu (1922)/Nosferatu.mkv"}]))
    router.get(path="/Items").mock(return_value=httpx.Response(200, json={"Items": []}))
    req = await make(repo, MediaType.MOVIE, MOVIE_PATH + [S.DOWNLOADING], **MOVIE_FIELDS, progress=0.9)
    mon = monitor(core, settings)
    await mon.tick()
    await mon.tick()
    row = await repo.get(req.id)
    assert row.state == S.IMPORTING.value  # never failed because Jellyfin is slow
    assert await event_count(repo, "IMPORT_FAILED") == 1


async def test_blocked_import_emits_import_failed_with_sanitized_messages(settings, repo, core, router):
    configure(settings)
    router.get(path="/api/v3/queue/details").mock(return_value=httpx.Response(200, json=[
        queue_item(tracked="importBlocked", status="warning", sizeleft=0,
                   messages=[{"title": "Import failed", "messages": ["Unable to move file from http://10.0.0.5/x"]}])]))
    router.get(path="/api/v2/torrents/info").mock(return_value=httpx.Response(200, json=[]))
    router.get(path="/api/v3/moviefile").mock(return_value=httpx.Response(200, json=[]))
    req = await make(repo, MediaType.MOVIE, MOVIE_PATH + [S.DOWNLOADING], **MOVIE_FIELDS, progress=0.9)
    await monitor(core, settings).tick()
    assert (await repo.get(req.id)).state == S.IMPORTING.value
    cur = await repo.conn.execute("SELECT payload FROM events WHERE code='IMPORT_FAILED'")
    payload = (await cur.fetchone())[0]
    assert "10.0.0.5" not in payload and "<http-url>" in payload


async def test_tv_stays_importing_until_every_aired_episode_is_present(settings, repo, core, router):
    configure(settings)
    router.get(path="/api/v3/queue/details").mock(return_value=httpx.Response(200, json=[
        queue_item(tracked="importing", status="completed", sizeleft=0, rec_id=56)]))
    router.get(path="/api/v2/torrents/info").mock(return_value=httpx.Response(200, json=[]))
    router.get(path="/api/v3/episode").mock(return_value=httpx.Response(200, json=[
        {"id": 1, "seasonNumber": 1, "episodeNumber": 1, "airDateUtc": "2020-01-01T00:00:00Z", "episodeFileId": 11},
        {"id": 2, "seasonNumber": 1, "episodeNumber": 2, "airDateUtc": "2020-01-08T00:00:00Z", "episodeFileId": 12},
        {"id": 3, "seasonNumber": 1, "episodeNumber": 3, "airDateUtc": "2999-01-01T00:00:00Z", "episodeFileId": 0},
    ]))
    files = router.get(path="/api/v3/episodefile").mock(return_value=httpx.Response(200, json=[
        {"id": 11, "path": "/tv/Flash Gordon/S01E01.mkv"}]))
    router.get(path="/Items").mock(return_value=httpx.Response(200, json={"Items": [
        {"Id": "jfs", "Name": "Flash Gordon", "ProviderIds": {"Tvdb": "81189"}}]}))
    router.get(path="/Shows/jfs/Episodes").mock(return_value=httpx.Response(200, json={
        "TotalRecordCount": 2, "Items": [{"ParentIndexNumber": 1}, {"ParentIndexNumber": 1}]}))
    req = await make(repo, MediaType.TV, MOVIE_PATH + [S.DOWNLOADING], tvdb_id=81189, arr_id=5,
                     download_id="ABC123", progress=0.5)
    mon = monitor(core, settings)
    await mon.tick()
    assert (await repo.get(req.id)).state == S.IMPORTING.value  # 1 of 2 aired episodes on disk

    files.mock(return_value=httpx.Response(200, json=[
        {"id": 11, "path": "/tv/Flash Gordon/S01E01.mkv"}, {"id": 12, "path": "/tv/Flash Gordon/S01E02.mkv"}]))
    await mon.tick()
    assert (await repo.get(req.id)).state == S.CHECKING_SUBTITLES.value


async def test_reconcile_adopts_existing_grab_without_posting_release(settings, repo, core, router):
    configure(settings)
    post = router.post(path="/api/v3/release").mock(return_value=httpx.Response(200, json={}))
    router.get(path="/api/v3/history/movie").mock(return_value=httpx.Response(200, json=[
        {"eventType": "grabbed", "downloadId": "ABC123", "data": {"guid": "g1"}}]))
    req = await make(repo, MediaType.MOVIE, [S.SEARCHING, S.AWAITING_APPROVAL, S.GRABBING], arr_id=7, tmdb_id=TMDB_NOSFERATU,
                     release_guid="g1", release_indexer_id=1, release_title="Nosferatu")
    adopted = await monitor(core, settings).reconcile()
    row = await repo.get(req.id)
    assert adopted == 1
    assert row.state == S.QUEUED.value and row.download_id == "ABC123"
    assert not post.called


async def test_reconcile_leaves_grabbing_row_alone_when_not_grabbed(settings, repo, core, router):
    configure(settings)
    router.get(path="/api/v3/history/movie").mock(return_value=httpx.Response(200, json=[]))
    req = await make(repo, MediaType.MOVIE, [S.SEARCHING, S.AWAITING_APPROVAL, S.GRABBING], arr_id=7, tmdb_id=TMDB_NOSFERATU,
                     release_guid="g1", release_indexer_id=1)
    assert await monitor(core, settings).reconcile() == 0
    assert (await repo.get(req.id)).state == S.GRABBING.value


async def test_queued_without_download_id_adopts_when_grab_appears(settings, repo, core, router):
    configure(settings)
    history = router.get(path="/api/v3/history/movie").mock(return_value=httpx.Response(200, json=[]))
    router.get(path="/api/v3/queue/details").mock(return_value=httpx.Response(200, json=[]))
    req = await make(repo, MediaType.MOVIE, MOVIE_PATH, arr_id=7, tmdb_id=TMDB_NOSFERATU, release_guid="g1",
                     release_indexer_id=1, last_progress_at=time.time())
    mon = monitor(core, settings)
    await mon.tick()
    assert (await repo.get(req.id)).download_id is None
    history.mock(return_value=httpx.Response(200, json=[
        {"eventType": "grabbed", "downloadId": "ABC123", "data": {"guid": "g1"}}]))
    await mon.tick()
    row = await repo.get(req.id)
    assert row.download_id == "ABC123" and row.state == S.QUEUED.value


async def test_queued_without_download_id_emits_stalled_after_timeout_once(settings, repo, core, router):
    configure(settings)
    router.get(path="/api/v3/history/movie").mock(return_value=httpx.Response(200, json=[]))
    req = await make(repo, MediaType.MOVIE, MOVIE_PATH, arr_id=7, tmdb_id=TMDB_NOSFERATU, release_guid="g1",
                     release_indexer_id=1, last_progress_at=time.time() - 120)
    mon = monitor(core, settings)
    await mon.tick()
    await mon.tick()
    assert (await repo.get(req.id)).state == S.QUEUED.value
    assert await event_count(repo, "DOWNLOAD_STALLED") == 1


async def test_owner_cancelled_download_is_removed_once_with_marker(settings, repo, core, router):
    configure(settings, dry_run=False)
    router.get(path="/api/v3/queue/details").mock(return_value=httpx.Response(200, json=[queue_item(rec_id=55)]))
    delete = router.delete(path="/api/v3/queue/55").mock(return_value=httpx.Response(200))
    req = await make(repo, MediaType.MOVIE, MOVIE_PATH + [S.CANCELLED], **MOVIE_FIELDS)
    mon = monitor(core, settings)
    await mon.tick()
    await mon.tick()
    assert delete.call_count == 1
    params = delete.calls.last.request.url.params
    assert params["blocklist"] == "false" and params["removeFromClient"] == "true"
    assert await repo.kv_get(f"removed:{req.id}") == "1"


async def test_cancelled_download_removal_is_skipped_in_dry_run(settings, repo, core, router):
    configure(settings, dry_run=True)
    router.get(path="/api/v3/queue/details").mock(return_value=httpx.Response(200, json=[queue_item(rec_id=55)]))
    delete = router.delete(path="/api/v3/queue/55").mock(return_value=httpx.Response(200))
    req = await make(repo, MediaType.MOVIE, MOVIE_PATH + [S.CANCELLED], **MOVIE_FIELDS)
    await monitor(core, settings).tick()
    assert not delete.called
    assert await repo.kv_get(f"removed:{req.id}") is None


# --- review fixes: F-02 (monitor side), F-06, F-07 ----------------------------------------------------


class RecordingOwner:
    def __init__(self):
        self.alerts: list[str] = []

    async def send_approval_card(self, req, kind, token, body):
        return 1

    async def send_alert(self, text, *, request=None):
        self.alerts.append(text)


async def test_cancelled_grab_without_download_id_is_resolved_via_history_and_removed(settings, repo, core, router):
    configure(settings, dry_run=False)
    core.owner = RecordingOwner()
    router.get(path="/api/v3/history/movie").mock(return_value=httpx.Response(200, json=[
        {"eventType": "grabbed", "downloadId": "ABC123", "data": {"guid": "g1"}}]))
    router.get(path="/api/v3/queue/details").mock(return_value=httpx.Response(200, json=[queue_item(rec_id=55)]))
    delete = router.delete(path="/api/v3/queue/55").mock(return_value=httpx.Response(200))
    req = await make(repo, MediaType.MOVIE, MOVIE_PATH + [S.CANCELLED], arr_id=7, tmdb_id=TMDB_NOSFERATU,
                     release_guid="g1", release_indexer_id=1)
    mon = monitor(core, settings)
    await mon.tick()
    await mon.tick()
    assert delete.call_count == 1
    assert delete.calls.last.request.url.params["blocklist"] == "false"
    assert (await repo.get(req.id)).download_id == "ABC123"
    assert await repo.kv_get(f"removed:{req.id}") == "1"
    assert core.owner.alerts == []


async def test_cancelled_grab_never_seen_in_history_is_reported_once_after_the_window(settings, repo, core, router):
    configure(settings, dry_run=False)
    core.owner = RecordingOwner()
    history = router.get(path="/api/v3/history/movie").mock(return_value=httpx.Response(200, json=[]))
    req = await make(repo, MediaType.MOVIE, MOVIE_PATH + [S.CANCELLED], arr_id=7, tmdb_id=TMDB_NOSFERATU,
                     release_guid="g1", release_indexer_id=1)
    await repo.conn.execute("UPDATE requests SET updated_at=? WHERE id=?", (time.time() - 3600, req.id))
    await repo.conn.commit()
    mon = monitor(core, settings)
    await mon.tick()
    await mon.tick()
    assert len(core.owner.alerts) == 1
    calls_before = history.call_count
    await mon.tick()
    assert history.call_count == calls_before  # no longer polled once reported
    assert await repo.kv_get(f"cancel_unresolved:{req.id}") == "1"


async def test_importing_with_queue_item_gone_and_no_file_fails_after_timeout(settings, repo, core, router):
    configure(settings)
    core.owner = RecordingOwner()
    router.get(path="/api/v3/queue/details").mock(return_value=httpx.Response(200, json=[]))
    router.get(path="/api/v2/torrents/info").mock(return_value=httpx.Response(200, json=[]))
    router.get(path="/api/v3/moviefile").mock(return_value=httpx.Response(200, json=[]))
    router.get(path="/api/v3/movie/7").mock(return_value=httpx.Response(200, json={"hasFile": False}))
    req = await make(repo, MediaType.MOVIE, MOVIE_PATH + [S.DOWNLOADING, S.IMPORTING], **MOVIE_FIELDS, progress=0.9)
    await repo.kv_set(f"import_since:{req.id}", str(time.time() - settings.import_timeout_s - 60))
    mon = monitor(core, settings)
    await mon.tick()
    row = await repo.get(req.id)
    assert row.state == S.FAILED.value and row.error_code == "import_failed"
    assert await event_count(repo, "IMPORT_FAILED") == 1
    assert len([a for a in core.owner.alerts if "/retry" in a]) == 1
    await mon.tick()  # terminal: nothing more to do, no second alert
    assert len([a for a in core.owner.alerts if "/retry" in a]) == 1


async def test_importing_with_file_on_disk_still_waits_for_jellyfin(settings, repo, core, router):
    configure(settings)
    settings.import_timeout_s = 0
    core.owner = RecordingOwner()
    router.get(path="/api/v3/queue/details").mock(return_value=httpx.Response(200, json=[]))
    router.get(path="/api/v2/torrents/info").mock(return_value=httpx.Response(200, json=[]))
    router.get(path="/api/v3/moviefile").mock(return_value=httpx.Response(200, json=[
        {"id": 9, "path": "/movies/Nosferatu (1922)/Nosferatu.mkv"}]))
    router.get(path="/Items").mock(return_value=httpx.Response(200, json={"Items": []}))
    req = await make(repo, MediaType.MOVIE, MOVIE_PATH + [S.DOWNLOADING, S.IMPORTING], **MOVIE_FIELDS, progress=0.9)
    await monitor(core, settings).tick()
    assert (await repo.get(req.id)).state == S.IMPORTING.value
    assert core.owner.alerts == []


async def test_waiting_for_jellyfin_alerts_once_then_one_reminder(settings, repo, core, router):
    configure(settings)
    settings.import_timeout_s = 0
    settings.event_cooldown_s = 0
    core.owner = RecordingOwner()
    router.get(path="/api/v3/queue/details").mock(return_value=httpx.Response(200, json=[]))
    router.get(path="/api/v2/torrents/info").mock(return_value=httpx.Response(200, json=[]))
    router.get(path="/api/v3/moviefile").mock(return_value=httpx.Response(200, json=[
        {"id": 9, "path": "/movies/Nosferatu (1922)/Nosferatu.mkv"}]))
    router.get(path="/Items").mock(return_value=httpx.Response(200, json={"Items": []}))
    req = await make(repo, MediaType.MOVIE, MOVIE_PATH + [S.DOWNLOADING, S.IMPORTING], **MOVIE_FIELDS, progress=0.9)
    mon = monitor(core, settings)
    for _ in range(4):
        await mon.tick()
    assert await event_count(repo, "IMPORT_FAILED") == 1  # every 30 s tick, still one alert
    await repo.kv_set(f"alerted:import_timeout:{req.id}", f"1,{time.time() - 25 * 3600}")
    await mon.tick()
    await mon.tick()
    assert await event_count(repo, "IMPORT_FAILED") == 2  # one reminder after 24 h, then silence


async def test_repeated_internal_errors_fail_the_request_once_after_max_retries(settings, repo, core, router):
    configure(settings)
    settings.max_retries = 3
    core.owner = RecordingOwner()
    router.get(path="/api/v2/torrents/info").mock(return_value=httpx.Response(200, json=[]))
    req = await make(repo, MediaType.MOVIE, MOVIE_PATH + [S.DOWNLOADING], **MOVIE_FIELDS, progress=0.2)
    mon = monitor(core, settings)

    async def boom(*_args, **_kwargs):
        raise RuntimeError("malformed queue payload")

    mon._queue_item = boom
    await mon.tick()
    await mon.tick()
    assert (await repo.get(req.id)).state == S.DOWNLOADING.value
    await mon.tick()
    row = await repo.get(req.id)
    assert row.state == S.FAILED.value and row.error_code == "internal_error"
    assert len([a for a in core.owner.alerts if "internal error" in a]) == 1
    await mon.tick()
    assert len([a for a in core.owner.alerts if "internal error" in a]) == 1


async def test_progress_only_update_refreshes_the_discord_status(settings, repo):
    """Regression: progress changes while DOWNLOADING must reach core.changed (the Discord bar), not just the DB."""
    from jellybot.workers.monitor import MonitorWorker

    calls = []

    class _Core:
        def __init__(self):
            self.s, self.repo = settings, repo

        async def changed(self, req):
            calls.append((req.state, req.progress))

    req = await repo.create(source=__import__("jellybot.models", fromlist=["RequestSource"]).RequestSource.DISCORD,
                            idempotency_key="p:1", requester_id="1", requester_name="u",
                            media_type=__import__("jellybot.models", fromlist=["MediaType"]).MediaType.MOVIE,
                            title="Nosferatu", year=1922, season=None)
    from jellybot.models import RequestState as S
    for target in (S.SEARCHING, S.AWAITING_APPROVAL, S.GRABBING, S.QUEUED, S.DOWNLOADING):
        await repo.transition(req.id, target, actor="t")
    await repo.update_fields(req.id, progress=0.2, eta_seconds=600, last_progress_at=__import__("time").time())
    worker = MonitorWorker.__new__(MonitorWorker)
    worker.core, worker.repo, worker.s = _Core(), repo, settings
    row = await repo.get(req.id)
    import time as _t
    now = _t.time()
    fields = MonitorWorker._progress_fields(row, 0.45, 300, now)
    await worker._download_phase(row, 0.45, True, now, fields, None, None)
    assert calls and calls[-1] == (S.DOWNLOADING.value, 0.45)
