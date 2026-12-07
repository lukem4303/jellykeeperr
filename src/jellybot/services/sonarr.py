"""Sonarr (v4, API v3) client. Same rules as Radarr: unmonitored add, no searches,
interactive search per season, exact guid grab, history correlation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from ..config import Settings
from ..models import ReleaseCandidate
from .base import ServiceError
from .normalize import QueueItem, parse_utc
from .radarr import ArrClient, ReleaseExpired

__all__ = ["EpisodeFile", "ReleaseExpired", "SonarrClient"]


@dataclass(frozen=True, slots=True)
class EpisodeFile:
    episode_id: int
    season: int
    episode: int
    path: str  # absolute path as Sonarr reports it


class SonarrClient(ArrClient):
    service = "sonarr"

    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None, retries: int = 2):
        super().__init__(
            settings.sonarr_url, settings.sonarr_api_key.get_secret_value(),
            quality_profile_id=settings.sonarr_quality_profile_id, root_folder=settings.sonarr_root_folder,
            timeout=settings.http_timeout_s, retries=retries, transport=transport,
        )
        self._language_profile_id = settings.sonarr_language_profile_id

    # -- identity -------------------------------------------------------------------
    async def lookup(self, term: str) -> list[dict]:
        """`term` may be a title or `tvdb:<id>`."""
        res = await self.get("/api/v3/series/lookup", params={"term": term})
        return [s for s in (res or []) if isinstance(s, dict)]

    async def lookup_tvdb(self, tvdb_id: int) -> dict | None:
        for s in await self.lookup(f"tvdb:{int(tvdb_id)}"):
            if int(s.get("tvdbId") or 0) == int(tvdb_id):
                return s
        return None

    async def get_by_tvdb(self, tvdb_id: int) -> dict | None:
        res = await self.get("/api/v3/series", params={"tvdbId": int(tvdb_id)})
        if isinstance(res, list):
            for s in res:
                if isinstance(s, dict) and s.get("id") and int(s.get("tvdbId") or 0) == int(tvdb_id):
                    return s
            return None
        return res if isinstance(res, dict) and res.get("id") else None

    async def add_series(self, tvdb_id: int, *, lookup: dict | None = None) -> dict:
        """Add unmonitored (series + every season), monitor=none, no searches. Existing series reused unchanged."""
        existing = await self.get_by_tvdb(tvdb_id)
        if existing:
            return existing
        base = lookup if lookup and int(lookup.get("tvdbId") or 0) == int(tvdb_id) else await self.lookup_tvdb(tvdb_id)
        if not base:
            raise ServiceError(self.service, "not_found", f"tvdb {tvdb_id} not found by lookup")
        seasons = [
            {"seasonNumber": int(s["seasonNumber"]), "monitored": False}
            for s in (base.get("seasons") or []) if isinstance(s, dict) and s.get("seasonNumber") is not None
        ]
        body = {k: v for k, v in base.items() if k not in ("id", "statistics")}
        body.update({
            "tvdbId": int(tvdb_id),
            "title": base.get("title"),
            "qualityProfileId": await self.quality_profile_id(),
            "rootFolderPath": await self.root_folder_path(),
            "seasonFolder": True,
            "monitored": False,
            "seasons": seasons,
            "addOptions": {"monitor": "none", "searchForMissingEpisodes": False,
                           "searchForCutoffUnmetEpisodes": False},
        })
        if self._language_profile_id:  # Sonarr v3 only
            body["languageProfileId"] = self._language_profile_id
        res = await self.post("/api/v3/series", json=body)
        if not isinstance(res, dict) or not res.get("id"):
            raise ServiceError(self.service, "bad_response", "add series returned no id")
        return res

    async def get_series(self, series_id: int) -> dict:
        return await self.get(f"/api/v3/series/{int(series_id)}") or {}

    # -- episodes / files -----------------------------------------------------------------
    async def episodes(self, series_id: int, season: int) -> list[dict]:
        res = await self.get("/api/v3/episode", params={"seriesId": int(series_id), "seasonNumber": int(season)})
        return [e for e in (res or []) if isinstance(e, dict) and e.get("seasonNumber") == int(season)]

    async def expected_episode_count(self, series_id: int, season: int, *, now: datetime | None = None) -> int:
        """Episodes of the season that have already aired (airDateUtc in the past)."""
        now = now or datetime.now(UTC)
        count = 0
        for e in await self.episodes(series_id, season):
            aired = parse_utc(e.get("airDateUtc"))
            if aired is not None and aired <= now:
                count += 1
        return count

    async def episode_id(self, series_id: int, season: int, episode: int) -> int | None:
        """Sonarr's episode id for SxxEyy (matched on episodeNumber), or None when the episode is not listed yet."""
        for e in await self.episodes(series_id, season):
            if e.get("episodeNumber") == int(episode) and e.get("id"):
                return int(e["id"])
        return None

    async def episode_has_file(self, series_id: int, season: int, episode: int) -> bool:
        """`hasFile` of one episode (single-episode requests complete on this, not on the whole season)."""
        for e in await self.episodes(series_id, season):
            if e.get("episodeNumber") == int(episode):
                return bool(e.get("hasFile"))
        return False

    async def get_episode_files(self, series_id: int, season: int) -> list[EpisodeFile]:
        """One entry per episode of `season` that has a file (multi-episode files repeat the path)."""
        eps = await self.episodes(series_id, season)
        files = await self.get("/api/v3/episodefile", params={"seriesId": int(series_id)}) or []
        path_by_id = {int(f["id"]): str(f["path"]) for f in files
                      if isinstance(f, dict) and f.get("id") and f.get("path")}
        out: list[EpisodeFile] = []
        for e in eps:
            fid = int(e.get("episodeFileId") or 0)
            if fid and fid in path_by_id:
                out.append(EpisodeFile(episode_id=int(e["id"]), season=int(e["seasonNumber"]),
                                       episode=int(e.get("episodeNumber") or 0), path=path_by_id[fid]))
        out.sort(key=lambda f: f.episode)
        return out

    # -- manual import (R7: a season pack replacing existing episode files) -------------------
    async def manual_import_candidates(self, download_id: str, series_id: int) -> list[dict]:
        """Sonarr's manual-import view of one download: every file with its episodes, quality and rejections."""
        res = await self.get("/api/v3/manualimport", params={
            "downloadId": download_id, "seriesId": int(series_id), "filterExistingFiles": "false"})
        return [i for i in (res or []) if isinstance(i, dict)] if isinstance(res, list) else []

    async def force_import(self, items: list[dict], download_id: str = "") -> int:
        """ManualImport command (importMode auto) for the given candidates. Returns the Sonarr command id.
        Never retried: a POST whose outcome is unknown must not run twice."""
        files = []
        for item in items:
            series = item.get("series") if isinstance(item.get("series"), dict) else {}
            series_id = series.get("id")
            if not series_id:
                raise ServiceError(self.service, "bad_response", "manual import candidate has no series")
            files.append({
                "path": item.get("path"),
                "folderName": item.get("folderName") or "",
                "seriesId": int(series_id),
                "episodeIds": [int(e["id"]) for e in item.get("episodes") or []],
                "quality": item.get("quality"),
                "languages": item.get("languages") or [],
                "releaseGroup": item.get("releaseGroup") or "",
                "downloadId": item.get("downloadId") or download_id or "",
                "indexerFlags": item.get("indexerFlags") or 0,
                "releaseType": item.get("releaseType") or "unknown",
            })
        res = await self.post("/api/v3/command", json={"name": "ManualImport", "importMode": "auto", "files": files})
        if not isinstance(res, dict) or not res.get("id"):
            raise ServiceError(self.service, "bad_response", "manual import command returned no id")
        return int(res["id"])

    # -- search / grab / correlate ----------------------------------------------------------
    async def releases(self, series_id: int, season: int) -> list[ReleaseCandidate]:
        return await self._releases({"seriesId": int(series_id), "seasonNumber": int(season)})

    async def releases_for_episode(self, episode_id: int) -> list[ReleaseCandidate]:
        """Interactive search for one episode (`GET /api/v3/release?episodeId=`)."""
        return await self._releases({"episodeId": int(episode_id)})

    async def find_grab(self, series_id: int, guid: str, season: int | None = None) -> str | None:
        params: dict[str, Any] = {"seriesId": int(series_id)}
        if season is not None:
            params["seasonNumber"] = int(season)
        return await self._find_grab("/api/v3/history/series", params, guid)

    async def queue_for(self, series_id: int) -> list[QueueItem]:
        return await self._queue({"seriesId": int(series_id)})
