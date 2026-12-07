"""Media clients and release normalization. All HTTP is mocked with respx; no network."""

from __future__ import annotations

import json

import httpx
import pytest
import respx
from pydantic import SecretStr

from jellybot import policy
from jellybot.models import Codec, MediaType
from jellybot.services.jellyfin import JellyfinClient
from jellybot.services.normalize import grabbed_download_id, normalize_release
from jellybot.services.qbittorrent import QbitClient
from jellybot.services.radarr import RadarrClient, ReleaseExpired
from jellybot.services.sonarr import SonarrClient

GB = 1024**3


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as r:
        yield r


def release_json(**kw) -> dict:
    base = {
        "guid": "g1", "indexerId": 1, "indexer": "idx", "title": "Nosferatu.1922.1080p.WEB-DL.x265-GRP",
        "size": 2 * GB, "seeders": 50, "protocol": "torrent", "fullSeason": False,
        "quality": {"quality": {"name": "WEBDL-1080p", "source": "webdl", "resolution": 1080}},
        "languages": [{"name": "English"}], "rejections": [], "customFormats": [],
    }
    base.update(kw)
    return base


# --- normalization --------------------------------------------------------------------

def test_cam_title_becomes_cam_source_and_is_hard_excluded():
    c = normalize_release(release_json(title="Nosferatu.1922.CAM.x264-GRP",
                                       quality={"quality": {"source": "unknown", "resolution": 0}}))
    assert c is not None and c.source == "cam"
    p = policy.Policy(media_type=MediaType.MOVIE, expected_year=1922)
    assert any(v.rule == "blocked_source" for v in policy.hard_exclusions(c, p))


def test_x265_and_h265_normalize_to_hevc():
    assert normalize_release(release_json(title="Nosferatu.1922.1080p.WEB-DL.x265-GRP")).codec is Codec.HEVC
    assert normalize_release(release_json(title="Nosferatu.1922.1080p.WEB-DL.H.265-GRP")).codec is Codec.HEVC
    assert normalize_release(release_json(title="Nosferatu.1922.1080p.WEB-DL.x264-GRP")).codec is Codec.H264


def test_full_season_pack_is_normalized():
    c = normalize_release(release_json(title="Flash.Gordon.S01.1080p.WEB-DL.x265", fullSeason=True,
                                       mappedSeasonNumber=1))
    assert c is not None and c.full_season is True and c.season_number == 1


def test_rejections_as_strings_and_objects():
    c = normalize_release(release_json(rejections=["Unknown movie"]))
    assert c.arr_rejections == ("Unknown movie",)
    c = normalize_release(release_json(rejections=[{"reason": "Wrong movie"}]))
    assert c.arr_rejections == ("Wrong movie",)
    # a wrong-identity rejection is a hard exclusion regardless of its shape
    p = policy.Policy(media_type=MediaType.MOVIE, expected_year=1922)
    assert any(v.rule == "identity_mismatch" for v in policy.hard_exclusions(c, p))


def test_unknown_seeders_stay_unknown_and_release_without_guid_is_dropped():
    c = normalize_release(release_json(seeders=None))
    assert c.seeders is None
    assert normalize_release(release_json(guid="")) is None


def test_grabbed_download_id_matches_guid_only():
    history = [
        {"eventType": "grabbed", "downloadId": "AAA", "data": {"guid": "other"}},
        {"eventType": "grabbed", "downloadId": "BBB", "data": {"guid": "g1"}},
    ]
    assert grabbed_download_id(history, "g1") == "BBB"
    assert grabbed_download_id(history, "missing") is None


# --- Radarr ---------------------------------------------------------------------------------

def radarr_settings(settings):
    settings.radarr_url = "http://radarr.test"
    settings.radarr_api_key = SecretStr("radarr-key-123")
    return settings


async def test_add_movie_is_unmonitored_and_never_searches(settings, router):
    radarr_settings(settings)
    router.get(path="/api/v3/movie").mock(return_value=httpx.Response(200, json=[]))
    router.get(path="/api/v3/movie/lookup/tmdb").mock(return_value=httpx.Response(200, json={
        "tmdbId": 438631, "title": "Nosferatu", "year": 1922, "id": 0, "monitored": True, "imdbId": "tt1160419",
    }))
    router.get(path="/api/v3/qualityprofile").mock(return_value=httpx.Response(200, json=[{"id": 4}]))
    router.get(path="/api/v3/rootfolder").mock(return_value=httpx.Response(200, json=[{"path": "/movies"}]))
    add = router.post(path="/api/v3/movie").mock(return_value=httpx.Response(201, json={"id": 7}))
    client = RadarrClient(settings, retries=0)
    movie = await client.add_movie(438631)
    assert movie["id"] == 7
    body = json.loads(add.calls.last.request.content)
    assert body["monitored"] is False
    assert body["addOptions"] == {"searchForMovie": False, "monitor": "none"}
    assert body["qualityProfileId"] == 4 and body["rootFolderPath"] == "/movies"


async def test_grab_404_is_release_expired(settings, router):
    radarr_settings(settings)
    router.post(path="/api/v3/release").mock(
        return_value=httpx.Response(404, json={"message": "Couldn't find requested release in cache"}))
    with pytest.raises(ReleaseExpired) as exc:
        await RadarrClient(settings, retries=0).grab("g1", 1)
    assert exc.value.code == "release_expired" and exc.value.status == 404


async def test_grab_posts_exact_guid_and_indexer(settings, router):
    radarr_settings(settings)
    post = router.post(path="/api/v3/release").mock(return_value=httpx.Response(200, json={}))
    await RadarrClient(settings, retries=0).grab("g1", 3)
    assert json.loads(post.calls.last.request.content) == {"guid": "g1", "indexerId": 3}


async def test_find_grab_picks_the_matching_guid(settings, router):
    radarr_settings(settings)
    hist = router.get(path="/api/v3/history/movie").mock(return_value=httpx.Response(200, json=[
        {"eventType": "grabbed", "downloadId": "AAA", "data": {"guid": "other"}},
        {"eventType": "grabbed", "downloadId": "BBB", "data": {"guid": "g1"}},
    ]))
    assert await RadarrClient(settings, retries=0).find_grab(7, "g1") == "BBB"
    assert hist.calls.last.request.url.params["eventType"] == "grabbed"
    assert hist.calls.last.request.url.params["movieId"] == "7"


async def test_remove_queue_item_blocklists_and_skips_redownload(settings, router):
    radarr_settings(settings)
    router.get(path="/api/v3/queue/details").mock(return_value=httpx.Response(200, json=[
        {"id": 55, "downloadId": "ABC123", "title": "Nosferatu"},
    ]))
    delete = router.delete(path="/api/v3/queue/55").mock(return_value=httpx.Response(200))
    client = RadarrClient(settings, retries=0)
    assert await client.remove_queue_item("abc123", blocklist=True, arr_id=7) is True
    params = delete.calls.last.request.url.params
    assert params["removeFromClient"] == "true" and params["blocklist"] == "true"
    assert params["skipRedownload"] == "true"


async def test_remove_queue_item_is_noop_when_gone(settings, router):
    radarr_settings(settings)
    router.get(path="/api/v3/queue/details").mock(return_value=httpx.Response(200, json=[]))
    delete = router.delete(path="/api/v3/queue/55").mock(return_value=httpx.Response(200))
    assert await RadarrClient(settings, retries=0).remove_queue_item("ABC123", blocklist=False, arr_id=7) is False
    assert not delete.called


# --- Sonarr -------------------------------------------------------------------------------

async def test_add_series_unmonitored_all_seasons_no_search(settings, router):
    settings.sonarr_url = "http://sonarr.test"
    settings.sonarr_api_key = SecretStr("sonarr-key-123")
    router.get(path="/api/v3/series").mock(return_value=httpx.Response(200, json=[]))
    router.get(path="/api/v3/series/lookup").mock(return_value=httpx.Response(200, json=[{
        "tvdbId": 81189, "title": "Flash Gordon", "monitored": True,
        "seasons": [{"seasonNumber": 1, "monitored": True}, {"seasonNumber": 2, "monitored": True}],
    }]))
    router.get(path="/api/v3/qualityprofile").mock(return_value=httpx.Response(200, json=[{"id": 2}]))
    router.get(path="/api/v3/rootfolder").mock(return_value=httpx.Response(200, json=[{"path": "/tv"}]))
    add = router.post(path="/api/v3/series").mock(return_value=httpx.Response(201, json={"id": 5}))
    await SonarrClient(settings, retries=0).add_series(81189)
    body = json.loads(add.calls.last.request.content)
    assert body["monitored"] is False
    assert all(s["monitored"] is False for s in body["seasons"])
    assert body["addOptions"]["searchForMissingEpisodes"] is False
    assert body["addOptions"]["monitor"] == "none"


async def test_get_episode_files_and_expected_count(settings, router):
    settings.sonarr_url = "http://sonarr.test"
    settings.sonarr_api_key = SecretStr("sonarr-key-123")
    router.get(path="/api/v3/episode").mock(return_value=httpx.Response(200, json=[
        {"id": 1, "seasonNumber": 1, "episodeNumber": 1, "airDateUtc": "2020-01-01T00:00:00Z", "episodeFileId": 11},
        {"id": 2, "seasonNumber": 1, "episodeNumber": 2, "airDateUtc": "2020-01-08T00:00:00Z", "episodeFileId": 0},
        {"id": 3, "seasonNumber": 1, "episodeNumber": 3, "airDateUtc": "2999-01-01T00:00:00Z", "episodeFileId": 0},
    ]))
    router.get(path="/api/v3/episodefile").mock(return_value=httpx.Response(200, json=[
        {"id": 11, "path": "/tv/Flash Gordon/S01E01.mkv"},
    ]))
    client = SonarrClient(settings, retries=0)
    assert await client.expected_episode_count(5, 1) == 2  # the future episode is not expected yet
    files = await client.get_episode_files(5, 1)
    assert [(f.episode_id, f.episode, f.path) for f in files] == [(1, 1, "/tv/Flash Gordon/S01E01.mkv")]


# --- qBittorrent -----------------------------------------------------------------------------

async def test_qbit_api_key_mode_sends_bearer_and_never_logs_in(settings, router):
    settings.qbit_url = "http://qbit.test"
    settings.qbit_username = ""
    settings.qbit_password = SecretStr("apikey-123456")
    login = router.post(path="/api/v2/auth/login").mock(return_value=httpx.Response(200, text="Ok."))
    info = router.get(path="/api/v2/torrents/info").mock(return_value=httpx.Response(200, json=[
        {"hash": "ABCDEF0123", "progress": 0.5, "eta": 600, "state": "pausedDL", "num_seeds": 3,
         "amount_left": 10, "dlspeed": 1},
    ]))
    torrents = await QbitClient(settings, retries=0).torrents(["abcdef0123"])
    assert info.calls.last.request.headers["authorization"] == "Bearer apikey-123456"
    assert not login.called
    assert torrents["abcdef0123"].state == "stoppedDL"  # pausedDL normalized


async def test_qbit_cookie_mode_logs_in_once_and_reuses_session(settings, router):
    settings.qbit_url = "http://qbit.test"
    settings.qbit_username = "admin"
    settings.qbit_password = SecretStr("secretpw-123")
    login = router.post(path="/api/v2/auth/login").mock(return_value=httpx.Response(
        200, text="Ok.", headers={"set-cookie": "SID=sess-789; path=/"}))
    info = router.get(path="/api/v2/torrents/info").mock(return_value=httpx.Response(200, json=[]))
    client = QbitClient(settings, retries=0)
    assert await client.torrents(["abc"]) == {}
    await client.torrents(["abc"])
    assert login.call_count == 1
    last = info.calls.last.request
    assert "authorization" not in last.headers
    assert "SID=sess-789" in last.headers["cookie"]
    assert login.calls.last.request.headers["referer"] == "http://qbit.test"


# --- Jellyfin ----------------------------------------------------------------------------------

async def test_jellyfin_auth_header_and_case_insensitive_provider_match(settings, router):
    settings.jellyfin_url = "http://jf.test"
    settings.jellyfin_api_key = SecretStr("jf-key-123456")
    items = router.get(path="/Items").mock(return_value=httpx.Response(200, json={"Items": [
        {"Id": "a", "Name": "Nosferatu", "ProductionYear": 1921, "ProviderIds": {"tmdb": "841"}},
        {"Id": "b", "Name": "Nosferatu", "ProductionYear": 1922, "ProviderIds": {"Tmdb": "438631"}},
    ]}))
    client = JellyfinClient(settings, retries=0)
    found = await client.find_movie(438631, "Nosferatu", 1922)
    assert found is not None and found["Id"] == "b"
    assert items.calls.last.request.headers["authorization"] == 'MediaBrowser Token="jf-key-123456"'
    assert await client.find_movie(999999, "Nosferatu", 1922) is None
