"""Shared harness for the search-first pipeline tests. respx mocks every service; nothing touches the network."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
from pydantic import SecretStr

from jellybot import approvals
from jellybot.core import Core
from jellybot.models import Availability, MediaType, RequestSource
from jellybot.services.prowlarr import ProwlarrClient
from jellybot.services.qbittorrent import QbitClient
from jellybot.services.radarr import RadarrClient
from jellybot.services.sonarr import SonarrClient
from jellybot.vpn import HomeIpProbe, VpnMonitor
from jellybot.workers.pipeline import PipelineWorker

GB = 1024**3
TMDB_NOSFERATU = 438631
IMDB_NOSFERATU = "tt1160419"
LOOKUP = {"title": "Nosferatu", "year": 1922, "tmdbId": TMDB_NOSFERATU, "imdbId": IMDB_NOSFERATU}
SYNCED_INDEXERS = [{"name": "IndexerA (Prowlarr)"}, {"name": "IndexerB (Prowlarr)"}]  # IndexerD not synced


class FakeAvail:
    state = Availability.ONLINE

    def summary(self):
        return {}


class FakeOwner:
    """Records every card as (kind, token, body) and every alert as text."""

    def __init__(self):
        self.cards: list[tuple[str, str, dict]] = []
        self.alerts: list[str] = []

    async def send_approval_card(self, req, kind, token, body):
        self.cards.append((kind.value, token, body))
        return 1

    async def send_alert(self, text, *, request=None):
        self.alerts.append(text)


def request_cards(owner: FakeOwner, kind: str = "request") -> list[tuple[str, dict]]:
    return [(t, b) for k, t, b in owner.cards if k == kind]


def make_core(settings, repo) -> tuple[Core, FakeOwner]:
    core = Core(settings, repo, FakeAvail())
    core.set_callback_secret(b"s" * 32)
    core.owner = FakeOwner()
    return core, core.owner


def configure(settings, *, dry_run: bool) -> None:
    settings.dry_run = dry_run
    settings.radarr_url = "http://radarr.test"
    settings.radarr_api_key = SecretStr("radarr-key-123")
    settings.sonarr_url = "http://sonarr.test"
    settings.sonarr_api_key = SecretStr("sonarr-key-123")
    settings.prowlarr_url = "http://prowlarr.test"
    settings.prowlarr_api_key = SecretStr("prowlarr-key-123")
    settings.policy_min_seeders = 20


def prow(guid: str, *, title: str = "Nosferatu.1922.1080p.WEB-DL.x265-GRP", size: int = 2 * GB, seeders: int | None = 50,
         leechers: int = 5, indexer: str = "IndexerA", indexer_id: int = 1, tmdb: int | None = TMDB_NOSFERATU,
         imdb: str | None = None, protocol: str = "torrent") -> dict:
    """One Prowlarr /api/v1/search result (the fields the live API returns)."""
    raw = {"guid": guid, "indexerId": indexer_id, "indexer": indexer, "title": title, "size": size,
           "seeders": seeders, "leechers": leechers, "protocol": protocol, "age": 3, "ageHours": 72.0,
           "infoUrl": f"https://info.test/{guid}", "publishDate": "2026-12-03T10:00:00Z", "categories": [2000],
           "fileName": f"{guid}.torrent", "sortTitle": title.lower()}
    if tmdb is not None:
        raw["tmdbId"] = tmdb
    if imdb is not None:
        raw["imdbId"] = imdb
    return raw


def arr_release(guid: str, *, title: str = "Nosferatu.1922.1080p.WEB-DL.x265-GRP", size: int = 2 * GB,
                seeders: int = 50, indexer_id: int = 1) -> dict:
    """One Radarr /api/v3/release (interactive search) result for the same release."""
    return {
        "guid": guid, "indexerId": indexer_id, "indexer": "IndexerA (Prowlarr)", "title": title, "size": size,
        "seeders": seeders, "protocol": "torrent", "fullSeason": False, "rejections": [],
        "quality": {"quality": {"name": "WEBDL-1080p", "source": "webdl", "resolution": 1080}},
        "languages": [{"name": "English"}], "customFormats": [],
    }


def wire_prowlarr(router, results: list[dict]):
    """Prowlarr search + Radarr/Sonarr indexer list. Returns the search route."""
    router.get(path="/api/v3/indexer").mock(return_value=httpx.Response(200, json=SYNCED_INDEXERS))
    router.get(path="/api/v3/indexerstatus").mock(return_value=httpx.Response(200, json=[]))
    return router.get(path="/api/v1/search").mock(return_value=httpx.Response(200, json=results))


def dry_run_in_library_route(router):
    """Dry-run may read the library: the title is already there (unmonitored), so the match check can run."""
    router.get(path="/api/v3/movie").mock(return_value=httpx.Response(200, json=[
        {"id": 7, "tmdbId": TMDB_NOSFERATU, "monitored": False}]))


def wire_radarr(router, releases: list[dict], *, history: list[dict] | None = None) -> SimpleNamespace:
    """Radarr: lookup, add (unmonitored), interactive search, history, grab. Returns the routes by name."""
    router.get(path="/api/v3/movie/lookup").mock(return_value=httpx.Response(200, json=[LOOKUP]))
    router.get(path="/api/v3/movie/lookup/tmdb").mock(return_value=httpx.Response(200, json=LOOKUP))
    router.get(path="/api/v3/movie").mock(return_value=httpx.Response(200, json=[]))
    router.get(path="/api/v3/qualityprofile").mock(return_value=httpx.Response(200, json=[{"id": 1}]))
    router.get(path="/api/v3/rootfolder").mock(return_value=httpx.Response(200, json=[{"path": "/movies"}]))
    add = router.post(path="/api/v3/movie").mock(return_value=httpx.Response(201, json={"id": 7}))
    search = router.get(path="/api/v3/release").mock(return_value=httpx.Response(200, json=releases))
    router.get(path="/api/v3/history/movie").mock(return_value=httpx.Response(200, json=history or []))
    grab = router.post(path="/api/v3/release").mock(return_value=httpx.Response(200, json={}))
    return SimpleNamespace(add=add, search=search, grab=grab)


def grabbed(guid: str, download_id: str = "ABC123") -> dict:
    return {"eventType": "grabbed", "downloadId": download_id, "data": {"guid": guid}}


def calls(router, method: str, path: str) -> list:
    return [c for c in router.calls if c.request.method == method and c.request.url.path == path]


def pipeline(core, settings, vpn=None, **kw) -> PipelineWorker:
    return PipelineWorker(core, RadarrClient(settings, retries=0), SonarrClient(settings, retries=0), None,
                          grab_poll_delays=(0,), vpn=vpn, prowlarr=ProwlarrClient(settings, retries=0), **kw)


async def new_movie(core, repo, *, title="Nosferatu", year=1922, key=None):
    """Submit a movie: RESOLVING, no owner card."""
    res = await core.submit_request(
        source=RequestSource.DISCORD, idempotency_key=key or f"k-{title}-{year}", requester_id="u",
        requester_name="U", media_type=MediaType.MOVIE, title=title, year=year, season=None)
    assert res.ok, res.message
    return await repo.get(res.request.id)


async def approve(core, token: str) -> None:
    data = approvals.encode_callback(core.callback_secret, "ok", token)
    assert (await core.decide(callback_data=data, user_id=111, chat_id=111)).startswith("Approved")


async def reject(core, token: str) -> str:
    data = approvals.encode_callback(core.callback_secret, "no", token)
    return await core.decide(callback_data=data, user_id=111, chat_id=111)


async def count_events(repo, code: str) -> int:
    cur = await repo.conn.execute("SELECT COUNT(*) FROM events WHERE code=?", (code,))
    return (await cur.fetchone())[0]


def wire_tunnel(settings, router, *, status="connected", ip="193.19.207.99", home="24.184.59.93", responses=None):
    """qBittorrent (API-key mode) + home-IP lookup for the VPN check. Returns the maindata route."""
    settings.qbit_url = "http://qbit.test"
    settings.qbit_username = ""
    settings.qbit_password = SecretStr("apikey-123456")
    body = {"server_state": {"connection_status": status, "last_external_address_v4": ip}}
    route = router.get(path="/api/v2/sync/maindata")
    if responses is not None:
        route.mock(side_effect=responses)
    else:
        route.mock(return_value=httpx.Response(200, json=body))
    router.get(host="api.ipify.org").mock(return_value=httpx.Response(200, json={"ip": home}))
    return route


def vpn_for(settings, geo_fn=None) -> VpnMonitor:
    return VpnMonitor(settings, qbit=QbitClient(settings, retries=0), home_ip_fn=HomeIpProbe(settings.vpn_home_ip_url),
                      geo_fn=geo_fn)


def dumps(obj) -> str:
    return json.dumps(obj, sort_keys=True)
