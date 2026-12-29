"""Single-episode TV requests (docs/REQUEST_FLOW.md section 8).

Parser, duplicate rules, the v1 -> v2 migration, single-episode policy, the Prowlarr query, GRABBING through Sonarr's
episode search, monitor completion, and the card/status labels. respx mocks every service; nothing touches the network.
"""

from __future__ import annotations

import json
import time

import aiosqlite
import httpx
import pytest
import respx
from pydantic import SecretStr

from jellybot import db, policy
from jellybot.config import Settings
from jellybot.core import (
    EPISODE_CONFLICT_MESSAGE,
    EPISODE_FORMAT_MESSAGE,
    EPISODE_NEEDS_SEASON_MESSAGE,
    SEASON_FORMAT_MESSAGE,
    Core,
    parse_episode,
    parse_season_episode,
)
from jellybot.models import (
    Availability,
    Codec,
    MediaType,
    ReleaseCandidate,
    RequestSource,
)
from jellybot.models import (
    RequestState as S,
)
from jellybot.services.jellyfin import JellyfinClient
from jellybot.services.normalize import normalize_prowlarr, normalize_release, parse_episode_numbers
from jellybot.services.qbittorrent import QbitClient
from jellybot.services.sonarr import EpisodeFile, SonarrClient
from jellybot.workers.monitor import MonitorWorker
from jellybot.workers.subtitles import SubtitleWorker
from tests.pipeline_harness import (
    GB,
    approve,
    arr_release,
    calls,
    configure,
    grabbed,
    make_core,
    pipeline,
    prow,
    request_cards,
    wire_prowlarr,
)

FLASH_GORDON_TVDB = 81189


class FakeAvail:
    state = Availability.ONLINE

    def summary(self):
        return {}


class FakeOwner:
    def __init__(self):
        self.cards = []
        self.alerts = []

    async def send_approval_card(self, req, kind, token, body):
        self.cards.append((kind.value, token, body))
        return 1

    async def send_alert(self, text, *, request=None):
        self.alerts.append(text)


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as r:
        yield r


def submit_kwargs(**kw):
    base = {"source": RequestSource.DISCORD, "idempotency_key": "k", "requester_id": "u", "requester_name": "U",
            "media_type": MediaType.TV, "title": "Flash Gordon", "year": 1954, "season": None}
    base.update(kw)
    return base


async def new_episode(core, *, season="s01", episode="e05", key="ep-1", requester="u"):
    res = await core.submit_request(**submit_kwargs(idempotency_key=key, requester_id=requester,
                                                    season=season, episode=episode))
    assert res.ok, res.message
    return res.request


def episode_policy(**kw) -> policy.Policy:
    base = {"media_type": MediaType.TV, "expected_season": 1, "expected_episode": 5, "fallback_resolution": 720}
    base.update(kw)
    return policy.Policy(**base)


def ep_release(guid: str, *, res: int = 1080, size: int = 2 * GB, seeders: int = 50, season: int = 1,
               episodes: tuple[int, ...] = (5,), full_season: bool = False, codec: Codec = Codec.HEVC,
               source: str = "webdl") -> ReleaseCandidate:
    return ReleaseCandidate(
        guid=guid, indexer_id=1, title=f"Flash.Gordon.S{season:02d}.1080p.{source}", size_bytes=size, seeders=seeders,
        resolution=res, codec=codec, source=source, languages=("english",), protocol="torrent",
        full_season=full_season, season_number=season, episode_numbers=episodes,
    )


def excluded_rules(result: policy.SelectionResult) -> set[str]:
    return {v.rule for rc in result.excluded for v in rc.violations}


# --- parser --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("season,episode,expected", [
    ("s01e05", None, (1, 5)),
    ("S1E5", None, (1, 5)),
    ("1x05", None, (1, 5)),
    ("s01", "5", (1, 5)),
    ("s01", "e05", (1, 5)),
    ("s01", "E5", (1, 5)),
    ("season 1", 5, (1, 5)),
    ("s01e05", "5", (1, 5)),  # the same episode given twice is fine
    ("s01", None, (1, None)),
    (None, None, (None, None)),
    (3, None, (3, None)),
])
def test_season_and_episode_forms(season, episode, expected):
    assert parse_season_episode(season, episode) == expected


def test_episode_without_season_is_rejected_with_the_example():
    with pytest.raises(ValueError) as e:
        parse_season_episode(None, "5")
    assert str(e.value) == EPISODE_NEEDS_SEASON_MESSAGE == "Please include the season too, e.g. season:s01 episode:5"


@pytest.mark.parametrize("season,episode,message", [
    ("s01e05", "6", EPISODE_CONFLICT_MESSAGE),
    ("s01", "abc", EPISODE_FORMAT_MESSAGE),
    ("s01", "0", EPISODE_FORMAT_MESSAGE),
    ("s01", "1000", EPISODE_FORMAT_MESSAGE),
    ("s01e00", None, EPISODE_FORMAT_MESSAGE),
    ("third", "5", SEASON_FORMAT_MESSAGE),
])
def test_invalid_input_gets_a_clear_message(season, episode, message):
    with pytest.raises(ValueError) as e:
        parse_season_episode(season, episode)
    assert str(e.value) == message


@pytest.mark.parametrize("value,expected", [(5, 5), ("5", 5), ("e05", 5), ("E5", 5), ("episode 12", 12), (None, None)])
def test_episode_option_forms(value, expected):
    assert parse_episode(value) == expected


@pytest.mark.parametrize("value", ["five", "e", "-1", "0", "1000", 0])
def test_episode_option_rejects_other_text(value):
    with pytest.raises(ValueError):
        parse_episode(value)


async def test_submit_stores_season_and_episode(settings, repo):
    core = Core(settings, repo, FakeAvail())
    req = await new_episode(core, season="s01e05", episode=None)
    assert (req.season, req.episode, req.media_type) == (1, 5, "tv")


async def test_submit_rejects_episode_without_season(settings, repo):
    core = Core(settings, repo, FakeAvail())
    res = await core.submit_request(**submit_kwargs(season=None, episode="5"))
    assert not res.ok and res.message == "Please include the season too, e.g. season:s01 episode:5"
    assert await repo.list_by_state(["resolving"]) == []


async def test_movies_ignore_the_episode(settings, repo):
    core = Core(settings, repo, FakeAvail())
    res = await core.submit_request(**submit_kwargs(media_type=MediaType.MOVIE, title="Nosferatu", year=1922, season=None,
                                                    episode="5"))
    assert res.ok and res.request.episode is None and res.request.season is None


# --- duplicates --------------------------------------------------------------------------------------------

async def _create(repo, key, *, season, episode):
    return await repo.create(source=RequestSource.DISCORD, idempotency_key=key, requester_id="u", requester_name="U",
                             media_type=MediaType.TV, title="Flash Gordon", year=1954, season=season, episode=episode)


async def test_same_episode_is_a_duplicate_other_episodes_and_seasons_are_not(repo):
    await _create(repo, "a", season=1, episode=5)
    with pytest.raises(db.DuplicateRequest):
        await _create(repo, "b", season=1, episode=5)
    await _create(repo, "c", season=1, episode=6)  # another episode of the same season
    await _create(repo, "d", season=2, episode=5)  # the same episode number of another season


async def test_a_whole_season_and_one_of_its_episodes_are_different_requests(repo):
    await _create(repo, "season", season=1, episode=None)
    await _create(repo, "episode", season=1, episode=5)  # not a duplicate of the season request
    with pytest.raises(db.DuplicateRequest):
        await _create(repo, "season-again", season=1, episode=None)
    with pytest.raises(db.DuplicateRequest):
        await _create(repo, "episode-again", season=1, episode=5)


async def test_submit_reports_the_duplicate_of_an_episode(settings, repo):
    core = Core(settings, repo, FakeAvail())
    first = await new_episode(core, key="d1")
    again = await core.submit_request(**submit_kwargs(idempotency_key="d2", season="s01", episode="E5"))
    assert not again.ok and again.request is not None and again.request.public_id == first.public_id


# --- migration v1 -> v2 -----------------------------------------------------------------------------

async def test_a_v1_database_migrates_cleanly_to_v2(tmp_path):
    path = str(tmp_path / "v1.sqlite3")
    raw = await aiosqlite.connect(path, isolation_level=None)  # a database that only ever had migration v1
    for stmt in [s.strip() for s in db.MIGRATIONS[0].split(";") if s.strip()]:
        await raw.execute(stmt)
    await raw.execute("PRAGMA user_version=1")
    await raw.execute(
        "INSERT INTO requests(public_id, idempotency_key, source, requester_id, requester_name, media_type, title,"
        " year, season, state, created_at, updated_at) VALUES ('R1','discord:1','discord','u','U','tv','Flash Gordon',1954,"
        " 1,'resolving',1,1)")
    cur = await raw.execute("PRAGMA table_info(requests)")
    assert "episode" not in [r[1] for r in await cur.fetchall()]
    await raw.close()

    conn = await db.connect(path)  # runs the pending migrations
    try:
        cur = await conn.execute("PRAGMA user_version")
        assert (await cur.fetchone())[0] == 2 == len(db.MIGRATIONS)
        cur = await conn.execute("PRAGMA table_info(requests)")
        assert "episode" in [r[1] for r in await cur.fetchall()]
        repo = db.Repo(conn)
        old = await repo.get_by_public_id("R1")
        assert old is not None and old.season == 1 and old.episode is None and old.title == "Flash Gordon"
        new = await _create(repo, "after-migration", season=1, episode=5)
        assert new.episode == 5
    finally:
        await conn.close()


# --- policy: single-episode mode -------------------------------------------------------------------------

def test_the_exact_single_episode_is_proposed():
    result = policy.rank([ep_release("ok")], episode_policy())
    assert result.selected is not None and result.selected.candidate.guid == "ok"
    assert result.selected.violations == []


def test_a_season_pack_is_a_hard_exclusion_in_episode_mode():
    result = policy.rank([ep_release("pack", episodes=(), full_season=True, size=12 * GB)], episode_policy())
    assert result.selected is None and result.near_misses == []
    assert "season_pack" in excluded_rules(result)


@pytest.mark.parametrize("episodes", [(6,), (4,), (5, 6), ()])
def test_other_or_multiple_episodes_are_hard_exclusions(episodes):
    result = policy.rank([ep_release("wrong", episodes=episodes)], episode_policy())
    assert result.selected is None and result.near_misses == []
    assert excluded_rules(result) == {"episode_mismatch"}


def test_another_season_is_a_hard_exclusion():
    result = policy.rank([ep_release("s2", season=2)], episode_policy())
    assert result.selected is None and excluded_rules(result) == {"season_mismatch"}


def test_a_5_gb_episode_is_a_near_miss_not_a_selection():
    result = policy.rank([ep_release("big", size=5 * GB)], episode_policy())
    assert result.selected is None
    (near,) = result.near_misses
    assert [v.rule for v in near.violations] == ["size"]


def test_the_episode_size_cap_is_inclusive_at_4_gib():
    assert policy.rank([ep_release("edge", size=4 * GB)], episode_policy()).selected is not None
    assert policy.rank([ep_release("over", size=4 * GB + 1)], episode_policy()).selected is None


def test_720p_episode_is_the_fallback_when_no_1080p_qualifies():
    result = policy.rank([ep_release("weak1080", seeders=5), ep_release("p720", res=720, size=1 * GB)],
                         episode_policy())
    assert result.selected.candidate.guid == "p720" and result.fallback_used is True
    assert [rc.candidate.guid for rc in result.near_misses] == ["weak1080"]


def test_720p_episode_is_not_a_fallback_when_it_is_also_too_large():
    result = policy.rank([ep_release("p720-big", res=720, size=5 * GB)], episode_policy())
    assert result.selected is None and result.fallback_used is False


def test_the_policy_for_an_episode_request_comes_from_settings(settings):
    p = policy.Policy.from_settings(settings, MediaType.TV, season=1, episode=5)
    assert p.expected_episode == 5 and p.single_episode
    assert p.tv_max_episode_bytes == 4 * GB == settings.policy_tv_max_episode_bytes
    assert policy.Policy.from_settings(settings, MediaType.TV, season=1).single_episode is False


def test_the_setting_is_4_gib_by_default():
    assert Settings(_env_file=None).policy_tv_max_episode_bytes == 4294967296


# --- normalize: episode numbers from titles ----------------------------------------------------------------

@pytest.mark.parametrize("title,expected", [
    ("Flash.Gordon.S01E05.1080p.WEB-DL.x265-GRP", (5,)),
    ("Flash.Gordon.S01E05-E06.1080p.WEB-DL", (5, 6)),
    ("Flash.Gordon.S01E05E06.720p", (5, 6)),
    ("Flash.Gordon.S01E05-06.1080p", (5, 6)),
    ("Flash.Gordon.S01.1080p.WEB-DL", ()),  # season pack
    ("Nosferatu.1922.1080p.WEB-DL", ()),
])
def test_episode_numbers_from_release_titles(title, expected):
    assert parse_episode_numbers(title) == expected


def test_normalizers_fill_episode_numbers():
    p = normalize_prowlarr({"guid": "g", "indexerId": 1, "title": "Flash.Gordon.S01E05.1080p.WEB-DL", "size": 1})
    assert p.episode_numbers == (5,) and p.season_number == 1 and p.full_season is False
    a = normalize_release({"guid": "g", "indexerId": 1, "title": "Flash.Gordon.S01E05-E06.1080p.WEB-DL", "size": 1,
                           "seasonNumber": 1})
    assert a.episode_numbers == (5, 6)


# --- search: Prowlarr query and proposal --------------------------------------------------------------------

def wire_series(router, *, tvdb=FLASH_GORDON_TVDB):
    router.get(path="/api/v3/series/lookup").mock(return_value=httpx.Response(200, json=[
        {"title": "Flash Gordon", "year": 1954, "tvdbId": tvdb, "imdbId": None, "seasons": []}]))


async def test_search_query_is_title_season_episode_and_proposes_the_episode(settings, repo, router):
    configure(settings, dry_run=False)
    search = wire_prowlarr(router, [
        prow("g-season", title="Flash.Gordon.S01.1080p.WEB-DL.x265-GRP", tmdb=None, size=12 * GB, seeders=90),
        prow("g-other", title="Flash.Gordon.S01E06.1080p.WEB-DL.x265-GRP", tmdb=None, seeders=90),
        prow("g-ep5", title="Flash.Gordon.S01E05.1080p.WEB-DL.x265-GRP", tmdb=None, size=2 * GB, seeders=50),
    ])
    wire_series(router)
    core, owner = make_core(settings, repo)
    req = await new_episode(core)
    await pipeline(core, settings).tick()

    params = search.calls.last.request.url.params
    assert params["query"] == "Flash Gordon S01E05" and params["categories"] == "5000"
    (token, body), = request_cards(owner)
    assert body["release"]["guid"] == "g-ep5"
    assert {k: body["search"][k] for k in ("results", "ignored_indexer", "ignored_identity")} == {
        "results": 3, "ignored_indexer": 0, "ignored_identity": 0}
    assert body["season"] == 1 and body["episode"] == 5
    assert (await repo.get(req.id)).state == S.AWAITING_APPROVAL.value
    assert (await repo.get_approval(token))["kind"] == "request"


async def test_no_single_episode_release_goes_to_the_exception_path(settings, repo, router):
    configure(settings, dry_run=False)
    wire_prowlarr(router, [prow("g-pack", title="Flash.Gordon.S01.1080p.WEB-DL.x265-GRP", tmdb=None, size=12 * GB)])
    wire_series(router)
    core, owner = make_core(settings, repo)
    req = await new_episode(core)
    await pipeline(core, settings).tick()
    assert (await repo.get(req.id)).state == S.AWAITING_EXCEPTION.value
    assert request_cards(owner) == [] and request_cards(owner, "exception") == []  # no pack is ever offered


# --- GRABBING: Sonarr episode id, episode search, exact grab -------------------------------------------------

def grab_posts(router) -> list[dict]:
    return [json.loads(c.request.content) for c in calls(router, "POST", "/api/v3/release")]


async def test_grabbing_searches_the_episode_and_grabs_exactly_the_approved_guid(settings, repo, router):
    configure(settings, dry_run=False)
    wire_prowlarr(router, [
        prow("g-ep5", title="Flash.Gordon.S01E05.1080p.WEB-DL.x265-GRP", tmdb=None, size=2 * GB, seeders=50),
        prow("g-ep5-b", title="Flash.Gordon.S01E05.1080p.WEB-DL.x265-ALT", tmdb=None, size=2 * GB, seeders=30, indexer_id=2),
    ])
    wire_series(router)
    router.get(path="/api/v3/series").mock(return_value=httpx.Response(200, json=[]))
    router.post(path="/api/v3/series").mock(return_value=httpx.Response(201, json={
        "id": 5, "title": "Flash Gordon", "monitored": False}))
    router.get(path="/api/v3/qualityprofile").mock(return_value=httpx.Response(200, json=[{"id": 1}]))
    router.get(path="/api/v3/rootfolder").mock(return_value=httpx.Response(200, json=[{"path": "/tv"}]))
    router.get(path="/api/v3/episode").mock(return_value=httpx.Response(200, json=[
        {"id": 500, "seasonNumber": 1, "episodeNumber": 4, "hasFile": False},
        {"id": 501, "seasonNumber": 1, "episodeNumber": 5, "hasFile": False},
        {"id": 502, "seasonNumber": 1, "episodeNumber": 6, "hasFile": False},
    ]))
    episode_search = router.get(path="/api/v3/release").mock(return_value=httpx.Response(200, json=[
        arr_release("g-ep5-b", title="Flash.Gordon.S01E05.1080p.WEB-DL.x265-ALT", size=2 * GB, seeders=30, indexer_id=2),
        arr_release("g-ep5", title="Flash.Gordon.S01E05.1080p.WEB-DL.x265-GRP", size=2 * GB, seeders=50),
    ]))
    router.get(path="/api/v3/history/series").mock(return_value=httpx.Response(200, json=[grabbed("g-ep5", "ABC123")]))
    router.post(path="/api/v3/release").mock(return_value=httpx.Response(200, json={}))
    core, owner = make_core(settings, repo)
    req = await new_episode(core)
    pl = pipeline(core, settings)
    await pl.tick()
    (token, body), = request_cards(owner)
    assert body["release"]["guid"] == "g-ep5"
    await approve(core, token)
    await pl.tick()

    search_params = episode_search.calls.last.request.url.params
    assert search_params["episodeId"] == "501" and "seriesId" not in search_params
    series_add = json.loads(calls(router, "POST", "/api/v3/series")[0].request.content)
    assert series_add["monitored"] is False and series_add["addOptions"]["searchForMissingEpisodes"] is False
    assert grab_posts(router) == [{"guid": "g-ep5", "indexerId": 1}]  # the approved release, not the other one
    row = await repo.get(req.id)
    assert row.state == S.QUEUED.value and row.download_id == "ABC123" and row.release_guid == "g-ep5"


async def test_an_episode_missing_from_sonarr_is_retried_not_grabbed(settings, repo, router):
    """Right after adding a series Sonarr may not list its episodes yet: wait, never grab."""
    configure(settings, dry_run=False)
    wire_prowlarr(router, [prow("g-ep5", title="Flash.Gordon.S01E05.1080p.WEB-DL.x265-GRP", tmdb=None)])
    wire_series(router)
    router.get(path="/api/v3/series").mock(return_value=httpx.Response(200, json=[{"id": 5, "tvdbId": FLASH_GORDON_TVDB}]))
    router.get(path="/api/v3/episode").mock(return_value=httpx.Response(200, json=[]))
    release = router.get(path="/api/v3/release").mock(return_value=httpx.Response(200, json=[]))
    core, owner = make_core(settings, repo)
    req = await new_episode(core)
    pl = pipeline(core, settings)
    await pl.tick()
    (token, _), = request_cards(owner)
    await approve(core, token)
    await pl.tick()
    assert not release.called and grab_posts(router) == []
    row = await repo.get(req.id)
    assert row.state == S.GRABBING.value and row.retries == 1  # backoff; the approval stands, nothing else grabbed


# --- card and status labels ---------------------------------------------------------------------------------

async def test_the_approval_card_title_shows_s01e05(settings, repo, router):
    from jellybot.bots import render
    from jellybot.models import ApprovalKind

    configure(settings, dry_run=False)
    wire_prowlarr(router, [prow("g-ep5", title="Flash.Gordon.S01E05.1080p.WEB-DL.x265-GRP", tmdb=None)])
    wire_series(router)
    core, owner = make_core(settings, repo)
    req = await new_episode(core)
    await pipeline(core, settings).tick()
    (_, body), = request_cards(owner)
    row = await repo.get(req.id)
    card = render.tg_card_html(row, ApprovalKind.REQUEST, body)
    assert "<b>Flash Gordon (1954) S01E05</b>" in card
    assert "Torrent: <code>Flash.Gordon.S01E05.1080p.WEB-DL.x265-GRP</code>" in card


async def test_discord_status_embed_and_request_list_show_s01e05(settings, repo):
    from jellybot.bots import render

    core, _ = make_core(settings, repo)
    req = await new_episode(core)
    escaped = render.discord_escape("Flash Gordon (1954) S01E05")  # Discord escapes the parentheses
    assert render.discord_status_embed(req)["title"] == escaped
    assert escaped in render.public_status_line(req)
    whole = await core.submit_request(**submit_kwargs(idempotency_key="whole", season="s02", episode=None))
    assert render.discord_status_embed(whole.request)["title"] == render.discord_escape("Flash Gordon (1954) S02")


async def test_the_discord_slash_command_has_the_episode_option_and_passes_it_on(settings, repo):
    from jellybot.bots.discord_bot import Caller, DiscordBot

    s = settings.model_copy(update={"discord_guild_ids": [1], "discord_channel_ids": [], "discord_user_ids": [],
                                    "discord_role_ids": []})
    core = Core(s, repo, FakeAvail())
    bot = DiscordBot(core, s)
    names = [p.name for p in bot.client.tree.get_command("jellyadd").parameters]
    assert "episode" in names
    caller = Caller(user_id=42, user_name="Alice", guild_id=1, channel_id=10, event_id=555)
    res = await bot.submit(caller, title="Flash Gordon", year=1954, media_type=MediaType.TV, season="s01", episode="E5")
    assert res.ok and (res.request.season, res.request.episode) == (1, 5)


def test_the_api_body_accepts_an_episode():
    from jellybot.api.app import SubmitBody

    body = SubmitBody(idempotency_key="hermes-ep-1", media_type="tv", title="Flash Gordon", year=1954, season="s01",
                      episode="e05")
    assert body.episode == "e05"


async def test_the_owner_notification_after_subtitles_names_the_episode(settings, repo):
    class Users:
        def __init__(self):
            self.texts = []

        async def update_status(self, req):
            pass

        async def notify_requester(self, req, text):
            self.texts.append(text)

    core = Core(settings, repo, FakeAvail())
    core.users = Users()
    core.owner = FakeOwner()
    settings.discord_dm_on_available = True
    req = await new_episode(core)
    await repo.update_fields(req.id, canonical_title="Flash Gordon", arr_id=5)
    row = await repo.get(req.id)
    worker = SubtitleWorker(core, radarr=None, sonarr=None, opensubs=None)
    groups = {"existing": [], "written": ["S01E05"], "missing": [], "skipped": [], "written_": [], "pending": []}
    await worker._after_available(row, {"videos": {}}, "ok", groups, None)
    assert core.users.texts == ["🎬 Flash Gordon S01E05 has been imported and is ready to watch on Jellyfin!"]


class _EpisodeFiles:
    async def get_episode_files(self, series_id: int, season: int):
        return [EpisodeFile(episode_id=501, season=1, episode=5, path="/tv/Flash Gordon/S01E05.mkv"),
                EpisodeFile(episode_id=502, season=1, episode=6, path="/tv/Flash Gordon/S01E06.mkv")]


async def test_subtitles_only_look_at_the_requested_episode_file(settings, repo):
    core = Core(settings, repo, FakeAvail())
    req = await new_episode(core)
    await repo.update_fields(req.id, arr_id=5)
    worker = SubtitleWorker(core, radarr=None, sonarr=_EpisodeFiles(), opensubs=None)
    videos = await worker._resolve_videos(await repo.get(req.id))
    assert list(videos) == ["/tv/Flash Gordon/S01E05.mkv"] and videos["/tv/Flash Gordon/S01E05.mkv"]["label"] == "S01E05"


# --- monitor: an episode is done when its own file and its own Jellyfin listing exist --------------------

def monitor_for(settings, core) -> MonitorWorker:
    return MonitorWorker(core, None, SonarrClient(settings, retries=0), QbitClient(settings, retries=0),
                         JellyfinClient(settings, retries=0))


async def test_episode_completes_on_its_own_file_and_its_own_jellyfin_listing(settings, repo, router):
    configure(settings, dry_run=False)
    settings.jellyfin_url = "http://jf.test"
    settings.jellyfin_api_key = SecretStr("jf-key-123")
    settings.stall_timeout_s = 60
    settings.import_timeout_s = 3600
    router.get(path="/api/v3/queue/details").mock(return_value=httpx.Response(200, json=[{
        "id": 56, "downloadId": "abc123", "title": "Flash Gordon", "status": "completed", "trackedDownloadState": "importing",
        "trackedDownloadStatus": "ok", "size": 100, "sizeleft": 0, "timeleft": "00:10:00", "statusMessages": []}]))
    router.get(path="/api/v2/torrents/info").mock(return_value=httpx.Response(200, json=[]))
    episodes = router.get(path="/api/v3/episode").mock(return_value=httpx.Response(200, json=[
        {"id": 501, "seasonNumber": 1, "episodeNumber": 5, "hasFile": False},
        {"id": 502, "seasonNumber": 1, "episodeNumber": 6, "hasFile": True},  # another episode is on disk
    ]))
    router.get(path="/Items").mock(return_value=httpx.Response(200, json={"Items": [
        {"Id": "jfs", "Name": "Flash Gordon", "ProviderIds": {"Tvdb": str(FLASH_GORDON_TVDB)}}]}))
    jellyfin = router.get(path="/Shows/jfs/Episodes").mock(return_value=httpx.Response(200, json={
        "TotalRecordCount": 1, "Items": [{"IndexNumber": 6, "ParentIndexNumber": 1}]}))
    core, _ = make_core(settings, repo)
    req = await repo.create(source=RequestSource.DISCORD, idempotency_key=f"mon-{time.time_ns()}", requester_id="u",
                            requester_name="U", media_type=MediaType.TV, title="Flash Gordon", year=1954, season=1,
                            episode=5)
    for target in (S.SEARCHING, S.AWAITING_APPROVAL, S.GRABBING, S.QUEUED, S.DOWNLOADING):
        await repo.transition(req.id, target, actor="test", expect=None)
    await repo.update_fields(req.id, tvdb_id=FLASH_GORDON_TVDB, arr_id=5, canonical_title="Flash Gordon", download_id="ABC123",
                             progress=0.5)
    mon = monitor_for(settings, core)

    await mon.tick()  # episode 6 is on disk, episode 5 is not
    assert (await repo.get(req.id)).state == S.IMPORTING.value

    episodes.mock(return_value=httpx.Response(200, json=[
        {"id": 501, "seasonNumber": 1, "episodeNumber": 5, "hasFile": True},
        {"id": 502, "seasonNumber": 1, "episodeNumber": 6, "hasFile": True}]))
    await mon.tick()  # episode 5 has its file, but Jellyfin does not list it yet
    assert (await repo.get(req.id)).state == S.IMPORTING.value

    jellyfin.mock(return_value=httpx.Response(200, json={
        "TotalRecordCount": 2, "Items": [{"IndexNumber": 5, "ParentIndexNumber": 1},
                                         {"IndexNumber": 6, "ParentIndexNumber": 1}]}))
    await mon.tick()
    assert (await repo.get(req.id)).state == S.CHECKING_SUBTITLES.value
