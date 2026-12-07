"""Strict English SRT path: path safety, atomic no-overwrite writes, provider rules, worker outcomes.

HTTP is mocked with respx (assert_all_mocked: an unmocked request fails the test, so nothing reaches
the real network). Radarr/Sonarr/owner/user notifiers are in-process fakes.
"""

from __future__ import annotations

import errno
import json
import os
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx
from pydantic import SecretStr

from jellybot.core import Core
from jellybot.models import MediaType, RequestSource
from jellybot.models import RequestState as S
from jellybot.services import bazarr as bazarr_mod
from jellybot.services import opensubtitles as opensubtitles_mod
from jellybot.services.base import ServiceError
from jellybot.services.opensubtitles import (
    OpenSubtitlesClient,
    _check_link,
    filter_candidates,
    is_public_address,
    parse_results,
)
from jellybot.services.sonarr import EpisodeFile
from jellybot.subtitles import paths as P
from jellybot.workers.subtitles import KV_PAUSE, SubtitleWorker

API = "api.opensubtitles.com"
DL = "dl.opensubtitles.com"
SEARCH_PATH = "/api/v1/subtitles"
DOWNLOAD_PATH = "/api/v1/download"
LOGIN_PATH = "/api/v1/login"
MAP = "/data=/nope;/data/media=/unused"  # overwritten per test where needed


# --- fakes ---------------------------------------------------------------------------------

class FakeAvail:
    def __init__(self):
        from jellybot.models import Availability

        self.state = Availability.ONLINE

    def summary(self) -> dict:
        return {}


class FakeOwner:
    def __init__(self):
        self.alerts: list[tuple[str, str | None]] = []

    async def send_approval_card(self, req, kind, token, body):
        return None

    async def send_alert(self, text, *, request=None):
        self.alerts.append((text, request.public_id if request else None))


class FakeUsers:
    def __init__(self):
        self.texts: list[str] = []
        self.updates = 0

    async def update_status(self, req):
        self.updates += 1

    async def notify_requester(self, req, text):
        self.texts.append(text)


class FakeRadarr:
    def __init__(self, files: dict[int, list[str]] | None = None):
        self.files = files or {}

    async def get_movie_files(self, movie_id: int) -> list[str]:
        return list(self.files.get(movie_id, []))


class FakeSonarr:
    def __init__(self, files: dict[tuple[int, int], list[EpisodeFile]] | None = None):
        self.files = files or {}

    async def get_episode_files(self, series_id: int, season: int) -> list[EpisodeFile]:
        return list(self.files.get((series_id, season), []))


class FakeBazarr:
    enabled = True

    def __init__(self, movie_has_en: bool = False):
        self.movie_has_en = movie_has_en
        self.scans = 0

    async def has_english_srt_movie(self, radarr_id: int) -> bool:
        return self.movie_has_en

    async def episodes_english_srt(self, series_id: int) -> set[int]:
        return set()

    async def scan_disk_movie(self, radarr_id: int) -> bool:
        self.scans += 1
        return True

    async def scan_disk_series(self, series_id: int) -> bool:
        self.scans += 1
        return True


# --- data helpers ------------------------------------------------------------------------

def srt_bytes(n: int = 4, tag: str = "line") -> bytes:
    blocks = []
    for i in range(n):
        s = i * 3
        blocks.append(f"{i + 1}\n00:00:{s:02d},000 --> 00:00:{s + 2:02d},000\nHello {tag} {i + 1}\n")
    return "\n".join(blocks).encode("utf-8")


ASS_BYTES = (b"[Script Info]\nTitle: x\n\n[Events]\nFormat: Layer, Start, End, Style, Text\n"
             b"Dialogue: 0,0:00:01.00,0:00:02.00,Default,Hello\n"
             b"Dialogue: 0,0:00:03.00,0:00:04.00,Default,World\n")


def hit(file_id: int, name: str | None = "Nosferatu.1922.1080p.BluRay-GRP.srt", *, season: int | None = None,
        episode: int | None = None, tmdb: int | None = 438631, language: str = "en") -> dict:
    files = [{"file_id": file_id, "file_name": name}]
    return {"id": str(file_id), "attributes": {
        "language": language, "release": "Nosferatu.1922.1080p.BluRay-GRP", "from_trusted": True,
        "hearing_impaired": False, "download_count": 10, "machine_translated": False, "ai_translated": False,
        "foreign_parts_only": False, "files": files,
        "feature_details": {"season_number": season, "episode_number": episode, "tmdb_id": tmdb,
                            "parent_tmdb_id": tmdb if season is not None else None},
    }}


def dl_ok(file_id: int, name: str | None = None, *, remaining: int | None = 10, reset: str | None = None) -> httpx.Response:
    body = {"link": f"https://{DL}/files/{file_id}.srt", "file_name": name or f"sub-{file_id}.srt",
            "remaining": remaining, "reset_time_utc": reset}
    return httpx.Response(200, json=body)


def touch(root: Path, rel: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\x00fake video")
    return p


async def checking_request(repo, *, title="Nosferatu", year=1922, media=MediaType.MOVIE, season=None, arr_id=7,
                           tmdb=438631, imdb=None):
    r = await repo.create(source=RequestSource.DISCORD, idempotency_key=f"d:{title}:{season}:{arr_id}",
                          requester_id="u1", requester_name="Tester", media_type=media, title=title,
                          year=year, season=season)
    await repo.update_fields(r.id, arr_id=arr_id, tmdb_id=tmdb, imdb_id=imdb, canonical_title=title)
    for st in (S.SEARCHING, S.AWAITING_APPROVAL, S.GRABBING, S.QUEUED, S.IMPORTING, S.CHECKING_SUBTITLES):
        r = await repo.transition(r.id, st, actor="test")
    return r


async def state_of(repo, rid: int) -> str:
    return (await repo.get(rid)).state


async def events_of(repo) -> list[tuple[str, int | None, str]]:
    cur = await repo.conn.execute("SELECT code, request_id, payload FROM events ORDER BY id")
    return [(r[0], r[1], r[2]) for r in await cur.fetchall()]


async def progress(repo, rid: int) -> dict:
    return json.loads(await repo.kv_get(f"subs:{rid}") or "{}")


# --- fixtures ----------------------------------------------------------------------------

@pytest.fixture
def media(tmp_path) -> Path:
    root = tmp_path / "media"
    (root / "Movies").mkdir(parents=True)
    (root / "Shows").mkdir()
    return root


@pytest.fixture
def cfg(settings, media):
    settings.media_root = str(media)
    settings.media_path_map = f"/data/media={media}"
    settings.dry_run = False
    settings.opensubtitles_api_key = SecretStr("os-api-key-test")
    settings.opensubtitles_username = "jelly-test-user"
    settings.opensubtitles_password = SecretStr("jelly-test-pass")
    return settings


@pytest.fixture
def router():
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as r:
        r.post(host=API, path=LOGIN_PATH).mock(
            return_value=httpx.Response(200, json={"token": "jwt-test", "base_url": API}))
        yield r


@pytest.fixture
async def make(cfg, repo):
    providers: list[OpenSubtitlesClient] = []

    def _make(*, radarr=None, sonarr=None, bazarr=None, jellyfin=None, **kw) -> SubtitleWorker:
        core = Core(cfg, repo, FakeAvail())
        core.owner = FakeOwner()
        core.users = FakeUsers()
        provider = OpenSubtitlesClient(cfg, min_interval_s=0)
        providers.append(provider)
        return SubtitleWorker(core, radarr or FakeRadarr(), sonarr or FakeSonarr(), provider, bazarr, jellyfin, **kw)

    yield _make
    for p in providers:
        await p.aclose()


async def tick_until_available(worker, repo, rid: int, max_ticks: int = 30) -> int:
    for n in range(1, max_ticks + 1):
        await worker.tick()
        if await state_of(repo, rid) == S.AVAILABLE.value:
            return n
    raise AssertionError(f"request {rid} still {await state_of(repo, rid)} after {max_ticks} ticks")


def search_route(router, handler=None, *, data=None):
    route = router.get(host=API, path=SEARCH_PATH)
    if handler is not None:
        return route.mock(side_effect=handler)
    return route.mock(return_value=httpx.Response(200, json={"data": data or []}))


def fetch_route(router, body: bytes = b""):
    return router.get(host=DL).mock(return_value=httpx.Response(200, content=body or srt_bytes()))


# --- path mapping and safety --------------------------------------------------------------

def test_map_arr_path_longest_prefix_wins():
    mp = "/data=/mnt/data;/data/media=/media;/data/media/Shows=/tv"
    assert P.map_arr_path("/data/media/Shows/A/a.mkv", mp) == "/tv/A/a.mkv"
    assert P.map_arr_path("/data/media/Movies/m.mkv", mp) == "/media/Movies/m.mkv"
    assert P.map_arr_path("/data/mediaX/m.mkv", mp) == "/mnt/data/mediaX/m.mkv"
    assert P.map_arr_path("/elsewhere/m.mkv", mp) == "/elsewhere/m.mkv"  # unmapped: passes through


@pytest.mark.parametrize("bad", ["/data/media/../../etc/passwd.mkv", "relative/x.mkv", "/data/media/x\x00.mkv",
                                 "/data/media/Movies/../../../x.mkv"])
def test_traversal_components_are_refused(media, bad):
    with pytest.raises(P.PathRefused) as e:
        P.plan_target(bad, media_root=str(media), path_map="/data/media=" + str(media))
    assert e.value.code == P.BAD_PATH


def test_stem_with_separator_is_refused(media):
    touch(media, "Movies/bad\\name.mkv")
    with pytest.raises(P.PathRefused) as e:
        P.plan_target("/data/media/Movies/bad\\name.mkv", media_root=str(media),
                      path_map=f"/data/media={media}")
    assert e.value.code == P.BAD_STEM


def test_symlinked_directory_pointing_outside_root_is_refused(tmp_path, media):
    outside = tmp_path / "outside"
    touch(outside, "Evil.mkv")
    (media / "Movies" / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(P.PathRefused) as e:
        P.plan_target("/data/media/Movies/link/Evil.mkv", media_root=str(media), path_map=f"/data/media={media}")
    assert e.value.code == P.OUTSIDE_ROOT


def test_symlinked_video_pointing_outside_root_is_refused(tmp_path, media):
    outside = tmp_path / "outside"
    evil = touch(outside, "Evil.mkv")
    (media / "Movies" / "Linked.mkv").symlink_to(evil)
    with pytest.raises(P.PathRefused) as e:
        P.plan_target("/data/media/Movies/Linked.mkv", media_root=str(media), path_map=f"/data/media={media}")
    assert e.value.code == P.OUTSIDE_ROOT
    assert not (outside / "Linked.en.srt").exists()


def test_inside_root_target_is_planned_next_to_video(media):
    touch(media, "Movies/Nosferatu (1922)/Nosferatu (1922).mkv")
    t = P.plan_target("/data/media/Movies/Nosferatu (1922)/Nosferatu (1922).mkv", media_root=str(media),
                      path_map=f"/data/media={media}")
    assert t.name == "Nosferatu (1922).en.srt"
    assert t.directory == os.path.realpath(media / "Movies" / "Nosferatu (1922)")


@pytest.mark.parametrize("sidecar", ["Movie.en.srt", "Movie.eng.srt", "Movie.english.srt", "Movie.EN.SRT",
                                     "Movie.en-US.srt", "Movie.eng.forced.srt"])
def test_existing_english_sidecar_blocks_planning(media, sidecar):
    touch(media, "Movies/Movie.mkv")
    (media / "Movies" / sidecar).write_bytes(b"existing")
    with pytest.raises(P.PathRefused) as e:
        P.plan_target("/data/media/Movies/Movie.mkv", media_root=str(media), path_map=f"/data/media={media}")
    assert e.value.code == P.EXISTS


def test_existing_symlink_at_target_blocks_planning(media):
    touch(media, "Movies/Movie.mkv")
    other = touch(media, "Movies/elsewhere.srt")
    (media / "Movies" / "Movie.en.srt").symlink_to(other)  # inside the root, still an existing English name
    with pytest.raises(P.PathRefused) as e:
        P.plan_target("/data/media/Movies/Movie.mkv", media_root=str(media), path_map=f"/data/media={media}")
    assert e.value.code == P.EXISTS


def test_non_english_sidecar_does_not_block(media):
    touch(media, "Movies/Movie.mkv")
    (media / "Movies" / "Movie.fr.srt").write_bytes(b"x")
    t = P.plan_target("/data/media/Movies/Movie.mkv", media_root=str(media), path_map=f"/data/media={media}")
    assert t.name == "Movie.en.srt"


def test_write_never_overwrites_when_target_appears_between_check_and_link(monkeypatch, media):
    touch(media, "Movies/Movie.mkv")
    target = P.plan_target("/data/media/Movies/Movie.mkv", media_root=str(media), path_map=f"/data/media={media}")
    real_link = os.link

    def racing_link(src, dst, **kw):  # someone else creates the target right before our link()
        Path(target.path).write_bytes(b"THEIRS")
        return real_link(src, dst, **kw)

    monkeypatch.setattr(os, "link", racing_link)
    with pytest.raises(P.PathRefused) as e:
        P.write_srt_atomic(target, srt_bytes(), media_root=str(media))
    assert e.value.code == P.EXISTS
    assert Path(target.path).read_bytes() == b"THEIRS"
    assert not list((media / "Movies").glob(".jellybot-*"))  # temp file cleaned up


def test_write_without_hard_links_still_never_overwrites(monkeypatch, media):
    touch(media, "Movies/Movie.mkv")
    target = P.plan_target("/data/media/Movies/Movie.mkv", media_root=str(media), path_map=f"/data/media={media}")
    Path(target.path).write_bytes(b"THEIRS")

    def no_links(*a, **kw):
        raise OSError(errno.EPERM, "hard links not supported")

    monkeypatch.setattr(os, "link", no_links)
    with pytest.raises(P.PathRefused) as e:
        P.write_srt_atomic(target, srt_bytes(), media_root=str(media))
    assert e.value.code == P.EXISTS
    assert Path(target.path).read_bytes() == b"THEIRS"


def test_atomic_write_creates_exact_bytes(media):
    touch(media, "Movies/Movie.mkv")
    target = P.plan_target("/data/media/Movies/Movie.mkv", media_root=str(media), path_map=f"/data/media={media}")
    data = srt_bytes(5)
    written = P.write_srt_atomic(target, data, media_root=str(media))
    assert Path(written).read_bytes() == data
    assert sorted(p.name for p in (media / "Movies").iterdir()) == ["Movie.en.srt", "Movie.mkv"]


# --- provider rules -------------------------------------------------------------------------

async def test_download_request_body_never_carries_sub_format(cfg, router):
    seen: list[dict] = []

    def capture(request: httpx.Request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"link": f"https://{DL}/files/9.srt", "file_name": "a.srt",
                                         "remaining": 5, "reset_time_utc": None})

    dl = router.post(host=API, path=DOWNLOAD_PATH).mock(side_effect=capture)
    client = OpenSubtitlesClient(cfg, min_interval_s=0)
    try:
        info = await client.download(9)
    finally:
        await client.aclose()
    assert info.file_name == "a.srt"
    assert dl.call_count == 1
    assert seen == [{"file_id": 9}]
    assert "sub_format" not in json.dumps(seen)


def test_filter_drops_non_srt_and_unnamed_before_download():
    raw = parse_results({"data": [hit(1, "Nosferatu.en.ass"), hit(2, None), hit(3, "Nosferatu.en.SRT"),
                                  hit(4, "Nosferatu.fr.srt", language="fr")]})
    fr = filter_candidates(raw, tmdb_id=438631)
    assert [c.file_id for c in fr.candidates] == [3]
    assert fr.dropped == {"not_srt": 1, "no_file_name": 1, "language": 1}


async def test_non_srt_candidates_are_never_downloaded(make, repo, media, router):
    touch(media, "Movies/Nosferatu (1922)/Nosferatu (1922).mkv")
    r = await checking_request(repo)
    worker = make(radarr=FakeRadarr({7: ["/data/media/Movies/Nosferatu (1922)/Nosferatu (1922).mkv"]}))
    search_route(router, data=[hit(2001, "Nosferatu.1922.en.ass"), hit(2002, None)])
    dl = router.post(host=API, path=DOWNLOAD_PATH).mock(return_value=dl_ok(2001))
    await tick_until_available(worker, repo, r.id)
    assert dl.call_count == 0
    assert (await repo.get(r.id)).subtitle_status == "missing"
    assert not list((media / "Movies" / "Nosferatu (1922)").glob("*.srt"))


async def test_429_stops_the_tick_and_the_attempt_is_retried_later(make, repo, media, router):
    touch(media, "Movies/Nosferatu (1922)/Nosferatu (1922).mkv")
    r = await checking_request(repo)
    worker = make(radarr=FakeRadarr({7: ["/data/media/Movies/Nosferatu (1922)/Nosferatu (1922).mkv"]}))
    search_route(router, data=[hit(3001, "Nosferatu.1922.en.srt"), hit(3002, "Nosferatu.1922.alt.en.srt")])
    dl = router.post(host=API, path=DOWNLOAD_PATH).mock(side_effect=[
        httpx.Response(429, json={"message": "slow down"}), dl_ok(3001, "Nosferatu.1922.en.srt")])
    fetch_route(router)
    assert await worker.tick() == 0  # rate limited: nothing more this tick
    assert dl.call_count == 1
    assert await state_of(repo, r.id) == S.CHECKING_SUBTITLES.value
    assert await worker.tick() == 1  # next tick retries the same candidate and succeeds
    assert dl.call_count == 2
    assert (media / "Movies" / "Nosferatu (1922)" / "Nosferatu (1922).en.srt").read_bytes() == srt_bytes()


async def test_quota_exhaustion_pauses_provider_until_reset(make, repo, media, router):
    for name in ("Nosferatu (1922)", "Charade (1963)"):
        touch(media, f"Movies/{name}/{name}.mkv")
    a = await checking_request(repo, title="Nosferatu", year=1922, arr_id=7)
    b = await checking_request(repo, title="Charade", year=1963, arr_id=8, tmdb=949)
    worker = make(radarr=FakeRadarr({7: ["/data/media/Movies/Nosferatu (1922)/Nosferatu (1922).mkv"],
                                     8: ["/data/media/Movies/Charade (1963)/Charade (1963).mkv"]}))
    reset = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    search = search_route(router, data=[hit(4001, "Nosferatu.1922.en.srt")])
    router.post(host=API, path=DOWNLOAD_PATH).mock(return_value=dl_ok(4001, "Nosferatu.1922.en.srt", remaining=0,
                                                                     reset=reset))
    fetch_route(router)
    assert await worker.tick() == 2
    assert search.call_count == 1  # the second request never reached the provider
    pause = float(await repo.kv_get(KV_PAUSE))
    assert pause > datetime.now(UTC).timestamp()
    assert (await repo.get(a.id)).subtitle_status == "ok"
    assert (await repo.get(b.id)).subtitle_status == "missing"


async def test_dry_run_downloads_and_writes_nothing(make, repo, cfg, media, router):
    cfg.dry_run = True
    touch(media, "Movies/Nosferatu (1922)/Nosferatu (1922).mkv")
    r = await checking_request(repo)
    worker = make(radarr=FakeRadarr({7: ["/data/media/Movies/Nosferatu (1922)/Nosferatu (1922).mkv"]}))
    search = search_route(router, data=[hit(5001)])
    dl = router.post(host=API, path=DOWNLOAD_PATH).mock(return_value=dl_ok(5001))
    fetch = fetch_route(router)
    assert await worker.tick() == 1
    assert (await repo.get(r.id)).subtitle_status == "skipped"
    assert search.call_count == dl.call_count == fetch.call_count == 0
    assert not list((media / "Movies" / "Nosferatu (1922)").glob("*.srt"))
    assert any(a[0].startswith("DRY RUN") for a in worker.core.owner.alerts)


@pytest.mark.parametrize("kind", [500, 400, "down"])
async def test_request_reaches_available_when_every_provider_call_fails(make, repo, media, router, kind):
    touch(media, "Movies/Nosferatu (1922)/Nosferatu (1922).mkv")
    r = await checking_request(repo)
    worker = make(radarr=FakeRadarr({7: ["/data/media/Movies/Nosferatu (1922)/Nosferatu (1922).mkv"]}))

    def failing(request: httpx.Request):
        if kind == "down":
            raise httpx.ConnectError("connection refused")
        return httpx.Response(kind, json={"errors": ["nope"]})

    search_route(router, failing)
    router.post(host=API, path=DOWNLOAD_PATH).mock(side_effect=failing)
    await tick_until_available(worker, repo, r.id)
    row = await repo.get(r.id)
    assert row.subtitle_status == "missing"
    assert [e[0] for e in await events_of(repo)] == ["SUBTITLE_NOT_FOUND"]


# --- worker outcomes --------------------------------------------------------------------------

async def test_valid_srt_is_written_and_request_becomes_available(make, repo, media, router):
    touch(media, "Movies/Nosferatu (1922)/Nosferatu (1922).mkv")
    r = await checking_request(repo)
    refreshed: list[str] = []

    async def jf(path: str):
        refreshed.append(path)

    worker = make(radarr=FakeRadarr({7: ["/data/media/Movies/Nosferatu (1922)/Nosferatu (1922).mkv"]}), jellyfin=jf)
    search_route(router, data=[hit(6001, "Nosferatu.1922.en.srt")])
    dl = router.post(host=API, path=DOWNLOAD_PATH).mock(return_value=dl_ok(6001, "Nosferatu.1922.en.srt"))
    fetch_route(router, srt_bytes(8))
    assert await worker.tick() == 1
    assert dl.call_count == 1
    out = media / "Movies" / "Nosferatu (1922)" / "Nosferatu (1922).en.srt"
    assert out.read_bytes() == srt_bytes(8)  # byte-for-byte, never converted
    row = await repo.get(r.id)
    assert row.state == S.AVAILABLE.value and row.subtitle_status == "ok"
    assert refreshed == ["/data/media/Movies/Nosferatu (1922)/Nosferatu (1922).mkv"]
    assert worker.core.users.texts and "ready to watch" in worker.core.users.texts[0]
    assert await events_of(repo) == []
    cur = await repo.conn.execute("SELECT action FROM audit WHERE request_id=? AND action='subtitle.write'", (r.id,))
    assert await cur.fetchall()


async def test_downloaded_ass_content_is_rejected_and_not_written(make, repo, media, router):
    touch(media, "Movies/Nosferatu (1922)/Nosferatu (1922).mkv")
    r = await checking_request(repo)
    worker = make(radarr=FakeRadarr({7: ["/data/media/Movies/Nosferatu (1922)/Nosferatu (1922).mkv"]}))
    search_route(router, data=[hit(7001, "Nosferatu.1922.srt")])  # name says .srt, content is ASS
    router.post(host=API, path=DOWNLOAD_PATH).mock(return_value=dl_ok(7001, "Nosferatu.1922.srt"))
    fetch_route(router, ASS_BYTES)
    await tick_until_available(worker, repo, r.id)
    assert (await repo.get(r.id)).subtitle_status == "missing"
    assert not list((media / "Movies" / "Nosferatu (1922)").glob("*.srt"))
    (_code, _rid, payload), = await events_of(repo)
    assert "invalid:ass_ssa" in payload


async def test_missing_subtitles_emit_event_and_owner_alert(make, repo, media, router):
    touch(media, "Movies/Nosferatu (1922)/Nosferatu (1922).mkv")
    r = await checking_request(repo)
    worker = make(radarr=FakeRadarr({7: ["/data/media/Movies/Nosferatu (1922)/Nosferatu (1922).mkv"]}))
    search_route(router, data=[])
    await tick_until_available(worker, repo, r.id)
    row = await repo.get(r.id)
    assert row.state == S.AVAILABLE.value and row.subtitle_status == "missing"
    events = await events_of(repo)
    assert [(e[0], e[1]) for e in events] == [("SUBTITLE_NOT_FOUND", r.id)]
    assert len(worker.core.owner.alerts) == 1
    assert "no valid English SRT" in worker.core.owner.alerts[0][0]
    assert worker.core.users.texts and "ready to watch" in worker.core.users.texts[0]


async def test_media_root_missing_is_skipped_but_available(make, repo, cfg, tmp_path, router):
    cfg.media_root = str(tmp_path / "not-mounted")
    r = await checking_request(repo)
    worker = make(radarr=FakeRadarr({7: ["/data/media/Movies/Nosferatu (1922)/Nosferatu (1922).mkv"]}))
    search = search_route(router, data=[hit(8001)])
    await tick_until_available(worker, repo, r.id)
    assert (await repo.get(r.id)).subtitle_status == "skipped"
    assert search.call_count == 0


async def test_existing_english_subtitle_is_accepted_without_provider_calls(make, repo, media, router):
    touch(media, "Movies/Nosferatu (1922)/Nosferatu (1922).mkv")
    (media / "Movies" / "Nosferatu (1922)" / "Nosferatu (1922).eng.srt").write_bytes(srt_bytes())
    r = await checking_request(repo)
    worker = make(radarr=FakeRadarr({7: ["/data/media/Movies/Nosferatu (1922)/Nosferatu (1922).mkv"]}))
    search = search_route(router, data=[hit(8101)])
    assert await worker.tick() == 1
    assert (await repo.get(r.id)).subtitle_status == "ok"
    assert search.call_count == 0


async def test_bazarr_reported_english_srt_short_circuits_provider(make, repo, media, router):
    touch(media, "Movies/Nosferatu (1922)/Nosferatu (1922).mkv")
    r = await checking_request(repo)
    worker = make(radarr=FakeRadarr({7: ["/data/media/Movies/Nosferatu (1922)/Nosferatu (1922).mkv"]}),
                  bazarr=FakeBazarr(movie_has_en=True))
    search = search_route(router, data=[hit(8201)])
    assert await worker.tick() == 1
    assert (await repo.get(r.id)).subtitle_status == "ok"
    assert search.call_count == 0


async def test_tv_season_progress_continues_across_ticks(make, repo, media, router):
    names = {e: f"Shows/Flash Gordon/Season 01/Flash Gordon - S01E0{e}.mkv" for e in (1, 2, 3)}
    for rel in names.values():
        touch(media, rel)
    files = {(70, 1): [EpisodeFile(episode_id=100 + e, season=1, episode=e, path=f"/data/media/{rel}")
                       for e, rel in names.items()]}
    r = await checking_request(repo, title="Flash Gordon", year=1954, media=MediaType.TV, season=1, arr_id=70,
                               tmdb=83867)
    worker = make(sonarr=FakeSonarr(files), max_downloads_per_tick=1)

    def episode_search(request: httpx.Request):
        ep = int(request.url.params["episode_number"])
        return httpx.Response(200, json={"data": [hit(1000 + ep, f"Flash.Gordon.S01E0{ep}.srt", season=1, episode=ep,
                                                      tmdb=83867)]})

    search_route(router, episode_search)

    def episode_download(request: httpx.Request):
        return dl_ok(json.loads(request.content)["file_id"], remaining=20)

    router.post(host=API, path=DOWNLOAD_PATH).mock(side_effect=episode_download)
    router.get(host=DL).mock(side_effect=lambda request: httpx.Response(
        200, content=srt_bytes(4, tag=request.url.path)))

    assert await worker.tick() == 0  # budget of one download: episode 1 only
    assert await state_of(repo, r.id) == S.CHECKING_SUBTITLES.value
    assert (await progress(repo, r.id))["downloads"] == 1
    assert (media / names[1]).with_suffix(".en.srt").exists()
    assert not (media / names[2]).with_suffix(".en.srt").exists()

    assert await worker.tick() == 0  # episode 2
    assert await worker.tick() == 1  # episode 3 completes the season
    for e in (1, 2, 3):
        assert (media / names[e]).with_suffix(".en.srt").exists()
    row = await repo.get(r.id)
    assert row.state == S.AVAILABLE.value and row.subtitle_status == "ok"
    assert worker.core.users.texts and "Flash Gordon Season 1" in worker.core.users.texts[0]


async def test_bazarr_client_is_read_only(settings):
    client = bazarr_mod.BazarrClient(settings)
    try:
        with pytest.raises(ServiceError) as e:
            await client.request("POST", "/api/movies", json={})
        assert e.value.code == "forbidden"
        with pytest.raises(ServiceError):
            await client.request("PATCH", "/api/movies", params={"radarrid": 1, "action": "search-missing"})
        assert await client.scan_disk_movie(1) is False  # disabled by default: no request at all
    finally:
        await client.aclose()


# --- lead review: link fallback, sidecars, identity fallbacks, moviehash -------------------------

@pytest.mark.parametrize("name", ["EPERM", "EOPNOTSUPP", "ENOTSUP", "EXDEV", "EMLINK", "ENOSYS"])
def test_cifs_link_errors_fall_back_to_exclusive_create_and_never_overwrite(monkeypatch, media, name):
    """Production media is an SMB share where hard links usually fail; each such errno must still
    produce exactly one file, and a second write must refuse rather than overwrite."""
    code = getattr(errno, name, None)
    if code is None:
        pytest.skip(f"errno {name} not available on this platform")
    touch(media, "Movies/Movie.mkv")
    target = P.plan_target("/data/media/Movies/Movie.mkv", media_root=str(media), path_map=f"/data/media={media}")

    def no_links(*a, **kw):
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(os, "link", no_links)
    data = srt_bytes(6)
    assert Path(P.write_srt_atomic(target, data, media_root=str(media))).read_bytes() == data
    with pytest.raises(P.PathRefused) as e:
        P.write_srt_atomic(target, srt_bytes(3, tag="second"), media_root=str(media))
    assert e.value.code == P.EXISTS
    assert Path(target.path).read_bytes() == data
    assert sorted(p.name for p in (media / "Movies").iterdir()) == ["Movie.en.srt", "Movie.mkv"]


@pytest.mark.parametrize("sidecar", ["Movie.en.forced.srt", "Movie.en.sdh.srt", "Movie.eng.hi.srt",
                                     "Movie.forced.en.srt", "Movie.en.cc.srt", "Movie.english.sdh.srt"])
def test_english_flavoured_sidecars_count_as_existing(media, sidecar):
    touch(media, "Movies/Movie.mkv")
    (media / "Movies" / sidecar).write_bytes(b"existing")
    with pytest.raises(P.PathRefused) as e:
        P.plan_target("/data/media/Movies/Movie.mkv", media_root=str(media), path_map=f"/data/media={media}")
    assert e.value.code == P.EXISTS


def test_osdb_hash_matches_reference_computation(tmp_path):
    data = bytes((i * 7 + 3) % 251 for i in range(3 * 65536 + 123))
    f = tmp_path / "video.mkv"
    f.write_bytes(data)
    head, last = data[:65536], data[-65536:]
    words = [int.from_bytes(head[i:i + 8], "little") for i in range(0, 65536, 8)]
    tail = [int.from_bytes(last[i:i + 8], "little") for i in range(0, 65536, 8)]
    expected = (len(data) + sum(words) + sum(tail)) % 2**64
    assert P.osdb_hash(str(f)) == f"{expected:016x}"


def test_osdb_hash_is_silent_when_unreadable_or_tiny(tmp_path):
    small = tmp_path / "tiny.mkv"
    small.write_bytes(b"x" * 1000)
    assert P.osdb_hash(str(small)) is None
    assert P.osdb_hash(str(tmp_path / "missing.mkv")) is None


async def test_movie_search_uses_imdb_when_tmdb_is_missing(make, repo, media, router):
    touch(media, "Movies/Nosferatu (1922)/Nosferatu (1922).mkv")
    r = await checking_request(repo, tmdb=None, imdb="tt1160419")
    worker = make(radarr=FakeRadarr({7: ["/data/media/Movies/Nosferatu (1922)/Nosferatu (1922).mkv"]}))
    seen = []

    def search(request: httpx.Request):
        seen.append(dict(request.url.params))
        return httpx.Response(200, json={"data": [hit(9101, "Nosferatu.1922.en.srt", tmdb=None)]})

    search_route(router, search)
    router.post(host=API, path=DOWNLOAD_PATH).mock(return_value=dl_ok(9101, "Nosferatu.1922.en.srt"))
    fetch_route(router)
    await tick_until_available(worker, repo, r.id)
    assert seen and seen[0]["imdb_id"] == "1160419" and "tmdb_id" not in seen[0]
    assert (await repo.get(r.id)).subtitle_status == "ok"


async def test_tv_search_falls_back_to_parent_imdb(make, repo, media, router):
    rel = "Shows/Flash Gordon/Season 01/Flash Gordon - S01E01.mkv"
    touch(media, rel)
    files = {(70, 1): [EpisodeFile(episode_id=101, season=1, episode=1, path=f"/data/media/{rel}")]}
    r = await checking_request(repo, title="Flash Gordon", year=1954, media=MediaType.TV, season=1, arr_id=70,
                               tmdb=None, imdb="tt9253866")
    worker = make(sonarr=FakeSonarr(files))
    seen = []

    def search(request: httpx.Request):
        seen.append(dict(request.url.params))
        return httpx.Response(200, json={"data": [hit(9201, "Flash.Gordon.S01E01.srt", season=1, episode=1, tmdb=None)]})

    search_route(router, search)
    router.post(host=API, path=DOWNLOAD_PATH).mock(return_value=dl_ok(9201, "Flash.Gordon.S01E01.srt"))
    fetch_route(router)
    await tick_until_available(worker, repo, r.id)
    assert seen[0]["parent_imdb_id"] == "9253866"
    assert "parent_tmdb_id" not in seen[0]
    assert (media / "Shows/Flash Gordon/Season 01/Flash Gordon - S01E01.en.srt").exists()


async def test_request_without_any_provider_id_is_missing_with_no_ids(make, repo, media, router):
    rel = "Shows/Flash Gordon/Season 01/Flash Gordon - S01E01.mkv"
    touch(media, rel)
    files = {(70, 1): [EpisodeFile(episode_id=101, season=1, episode=1, path=f"/data/media/{rel}")]}
    r = await checking_request(repo, title="Flash Gordon", year=1954, media=MediaType.TV, season=1, arr_id=70,
                               tmdb=None, imdb=None)
    worker = make(sonarr=FakeSonarr(files))
    search = search_route(router, data=[hit(9301)])
    await tick_until_available(worker, repo, r.id)
    assert search.call_count == 0
    (_code, _rid, payload), = await events_of(repo)
    assert "no_ids" in payload


async def test_search_carries_moviehash_and_exact_hash_match_ranks_first(make, repo, media, router):
    touch(media, "Movies/Nosferatu (1922)/Nosferatu (1922).mkv")
    video = media / "Movies" / "Nosferatu (1922)" / "Nosferatu (1922).mkv"
    video.write_bytes(bytes(range(256)) * 1024)  # 256 KiB: hashable
    expected = P.osdb_hash(str(video))
    assert expected is not None
    r = await checking_request(repo)
    worker = make(radarr=FakeRadarr({7: ["/data/media/Movies/Nosferatu (1922)/Nosferatu (1922).mkv"]}))
    seen = []

    def search(request: httpx.Request):
        seen.append(dict(request.url.params))
        return httpx.Response(200, json={"data": [
            hit(9401, "Nosferatu.1922.popular.srt"),
            {**hit(9402, "Nosferatu.1922.exact.srt"), "attributes": {
                **hit(9402, "Nosferatu.1922.exact.srt")["attributes"], "moviehash_match": True, "download_count": 1}},
        ]})

    search_route(router, search)
    dl = router.post(host=API, path=DOWNLOAD_PATH).mock(return_value=dl_ok(9402, "Nosferatu.1922.exact.srt"))
    fetch_route(router)
    await tick_until_available(worker, repo, r.id)
    assert seen[0]["moviehash"] == expected
    assert json.loads(dl.calls.last.request.content) == {"file_id": 9402}  # exact match downloaded first


async def test_unhashable_video_searches_without_moviehash(make, repo, media, router):
    touch(media, "Movies/Nosferatu (1922)/Nosferatu (1922).mkv")  # 16-byte stub: under 64 KiB
    r = await checking_request(repo)
    worker = make(radarr=FakeRadarr({7: ["/data/media/Movies/Nosferatu (1922)/Nosferatu (1922).mkv"]}))
    seen = []

    def search(request: httpx.Request):
        seen.append(dict(request.url.params))
        return httpx.Response(200, json={"data": [hit(9501, "Nosferatu.1922.en.srt")]})

    search_route(router, search)
    router.post(host=API, path=DOWNLOAD_PATH).mock(return_value=dl_ok(9501, "Nosferatu.1922.en.srt"))
    fetch_route(router)
    await tick_until_available(worker, repo, r.id)
    assert "moviehash" not in seen[0]
    assert (await repo.get(r.id)).subtitle_status == "ok"


# --- F-13: download links must resolve to public addresses ---------------------------------------

PUBLIC_IP = "93.184.216.34"


def table_resolver(table: dict[str, list[str]]):
    async def resolve(host: str) -> list[str]:
        if host not in table:
            raise socket.gaierror(f"no such host {host}")
        return table[host]

    return resolve


@pytest.fixture(autouse=True)
def no_real_dns(monkeypatch):
    """Every OpenSubtitles client in this module resolves to a public address; no test touches real DNS."""

    async def fake(host: str) -> list[str]:
        return [PUBLIC_IP]

    monkeypatch.setattr(opensubtitles_mod, "resolve_host", fake)


@pytest.mark.parametrize("addrs", [
    ["10.0.0.5"], ["192.168.1.1"], ["172.16.4.4"], ["127.0.0.1"], ["169.254.169.254"], ["0.0.0.0"],
    ["224.0.0.1"], ["240.0.0.1"], ["100.64.0.1"], ["::1"], ["fe80::1"], ["fc00::1"], ["ff02::1"],
    ["::ffff:10.0.0.5"], ["::ffff:127.0.0.1"], [PUBLIC_IP, "10.0.0.5"], [],
])
async def test_link_resolving_to_non_public_address_is_refused(addrs):
    with pytest.raises(ServiceError) as exc:
        await _check_link("https://dl.example.org/files/1.srt", table_resolver({"dl.example.org": addrs}))
    assert exc.value.code == "bad_response"


async def test_link_resolving_to_public_address_is_allowed():
    await _check_link("https://dl.example.org/files/1.srt", table_resolver({"dl.example.org": [PUBLIC_IP]}))


async def test_unresolvable_link_host_is_refused_as_unreachable():
    with pytest.raises(ServiceError) as exc:
        await _check_link("https://gone.example.org/x.srt", table_resolver({}))
    assert exc.value.code == "unreachable"


def test_is_public_address_classification():
    assert is_public_address(PUBLIC_IP) and is_public_address("2606:4700:4700::1111")
    assert not any(is_public_address(a) for a in ("10.1.2.3", "::1", "fe80::1", "not-an-ip", "::ffff:192.168.0.1"))


async def test_download_from_host_resolving_to_private_address_never_fetches(cfg, router):
    fetched = router.get(host="dl.internal.example").mock(return_value=httpx.Response(200, content=srt_bytes()))
    router.post(host=API, path=DOWNLOAD_PATH).mock(return_value=httpx.Response(
        200, json={"link": "https://dl.internal.example/files/9.srt", "file_name": "a.srt",
                   "remaining": 5, "reset_time_utc": None}))
    client = OpenSubtitlesClient(cfg, min_interval_s=0,
                                 resolver=table_resolver({"dl.internal.example": ["10.0.0.5"]}))
    try:
        with pytest.raises(ServiceError):
            await client.download(9)  # refused while validating the provider's link, before any GET
        with pytest.raises(ServiceError):
            await client.fetch("https://dl.internal.example/files/9.srt", max_bytes=10_000_000)
    finally:
        await client.aclose()
    assert fetched.call_count == 0


async def test_download_from_public_host_is_fetched(cfg, router):
    fetched = router.get(host="dl.public.example").mock(return_value=httpx.Response(200, content=srt_bytes()))
    client = OpenSubtitlesClient(cfg, min_interval_s=0,
                                 resolver=table_resolver({"dl.public.example": [PUBLIC_IP]}))
    try:
        data = await client.fetch("https://dl.public.example/files/9.srt", max_bytes=10_000_000)
    finally:
        await client.aclose()
    assert data == srt_bytes() and fetched.call_count == 1


async def test_redirect_hop_to_private_host_is_refused(cfg, router):
    router.get(host="dl.public.example").mock(return_value=httpx.Response(
        302, headers={"location": "https://intranet.example/secret.srt"}))
    inner = router.get(host="intranet.example").mock(return_value=httpx.Response(200, content=srt_bytes()))
    client = OpenSubtitlesClient(cfg, min_interval_s=0, resolver=table_resolver({
        "dl.public.example": [PUBLIC_IP], "intranet.example": ["192.168.0.10"]}))
    try:
        with pytest.raises(ServiceError):
            await client.fetch("https://dl.public.example/files/9.srt", max_bytes=10_000_000)
    finally:
        await client.aclose()
    assert inner.call_count == 0
