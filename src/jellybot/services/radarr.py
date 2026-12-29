"""Radarr API v3 client (plus `ArrClient`, the shared Radarr/Sonarr base).

Jellykeeperr policy enforced here:
* titles are added **unmonitored** with no search on add; an existing movie is
  reused unchanged (its monitoring is never touched);
* releases come from interactive search (`GET /api/v3/release`) and are grabbed
  by exact `guid` + `indexerId` (`POST /api/v3/release`);
* the grab response has no download id: correlation goes through history
  (`grabbed` record whose `data.guid` matches -> `downloadId`).
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from typing import Any

import httpx

from ..config import Settings
from ..models import ReleaseCandidate
from ..sanitize import redact
from .base import BaseClient, ServiceError
from .normalize import QueueItem, grabbed_download_id, normalize_queue, normalize_releases

log = logging.getLogger(__name__)

SEARCH_TIMEOUT_S = 90.0  # interactive search fans out to every indexer
GRAB_TIMEOUT_S = 60.0  # *arr fetches the .torrent before answering
# An unknown grab outcome (timeout, 5xx) is only resolved through history for this long; the POST is never repeated.
GRAB_WINDOW_S = GRAB_TIMEOUT_S + 120.0
INDEXER_CACHE_S = 600.0  # the set of indexers the *arr has (synced from Prowlarr) changes rarely
TEST_ALL_TIMEOUT_S = 90.0  # Test All re-checks every indexer (each may be slow or rate-limited)
PROWLARR_SUFFIX = " (Prowlarr)"


class ReleaseExpired(ServiceError):
    """404 on grab: the release is no longer in the *arr release cache (30 min TTL, lost on restart)."""

    def __init__(self, service: str, message: str = ""):
        super().__init__(service, "release_expired", message, 404)


class ArrClient(BaseClient):
    """Shared Radarr/Sonarr behaviour (API v3, `X-Api-Key`)."""

    service = "arr"

    def __init__(self, base_url: str, api_key: str, *, quality_profile_id: int = 0, root_folder: str = "",
                 timeout: float = 15.0, retries: int = 2, transport: httpx.AsyncBaseTransport | None = None):
        super().__init__(base_url, headers={"X-Api-Key": api_key, "Accept": "application/json"}, timeout=timeout,
                         retries=retries, secrets=(api_key,), transport=transport)
        self._quality_profile_setting = quality_profile_id
        self._root_folder_setting = root_folder
        self._quality_profile_id: int | None = None
        self._root_folder: str | None = None
        self._indexers: tuple[float, frozenset[str]] | None = None

    async def indexer_names(self) -> set[str]:
        """Lower-cased indexer names this *arr uses, with Prowlarr's " (Prowlarr)" suffix removed.
        Only these indexers are eligible for the search-first flow. Cached for INDEXER_CACHE_S."""
        now = time.monotonic()
        if self._indexers is not None and now < self._indexers[0]:
            return set(self._indexers[1])
        raw = await self.get("/api/v3/indexer") or []
        names: set[str] = set()
        for item in raw if isinstance(raw, list) else []:
            name = str(item.get("name") or "").strip() if isinstance(item, dict) else ""
            if name.endswith(PROWLARR_SUFFIX):
                name = name[: -len(PROWLARR_SUFFIX)].strip()
            if name:
                names.add(name.lower())
        self._indexers = (now + INDEXER_CACHE_S, frozenset(names))
        return names

    async def working_indexer_names(self) -> set[str]:
        """Indexer names (as indexer_names) that this *arr can search right now: interactive search enabled and
        not disabled after failures. Not cached: a card must only offer releases the *arr can actually grab.

        Failure state comes from `GET /api/v3/indexerstatus` when the *arr has it; Radarr 5 / Sonarr 4 builds
        without it (404) report the same thing through `GET /api/v3/health` (IndexerStatusCheck /
        IndexerLongTermStatusCheck list the disabled indexers; IndexerSearchCheck means none can search).
        """
        return {n.lower() for n in (await self.indexer_overview())["working"]}

    async def indexer_overview(self) -> dict[str, list[str]]:
        """{"working": [...], "down": [...]}: display names (without " (Prowlarr)") of the indexers this *arr has
        with interactive search on, split by whether it can search them right now. Same rules as
        `working_indexer_names`."""
        raw = await self.get("/api/v3/indexer") or []
        disabled_ids, disabled_names, none_searchable = await self._indexer_failures()
        working: list[str] = []
        down: list[str] = []
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict) or not item.get("enableInteractiveSearch", True):
                continue
            full = str(item.get("name") or "").strip()
            name = full[: -len(PROWLARR_SUFFIX)].strip() if full.endswith(PROWLARR_SUFFIX) else full
            if not name:
                continue
            bad = none_searchable or int(item.get("id") or 0) in disabled_ids or full.lower() in disabled_names
            (down if bad else working).append(name)
        return {"working": sorted(working, key=str.lower), "down": sorted(down, key=str.lower)}

    async def _indexer_failures(self) -> tuple[set[int], set[str], bool]:
        """(disabled indexer ids, disabled full indexer names lower-cased, no indexer can search at all)."""
        try:
            status = await self.get("/api/v3/indexerstatus") or []
        except ServiceError as e:
            if e.code != "not_found":
                raise
        else:
            now = datetime.now(UTC)
            ids: set[int] = set()
            for st in status if isinstance(status, list) else []:
                till = st.get("disabledTill") if isinstance(st, dict) else None
                if till:
                    try:
                        if datetime.fromisoformat(str(till)) > now:
                            ids.add(int(st.get("indexerId") or 0))
                    except ValueError:
                        continue
            return ids, set(), False
        health = await self.get("/api/v3/health") or []
        names: set[str] = set()
        none_searchable = False
        for h in health if isinstance(health, list) else []:
            if not isinstance(h, dict):
                continue
            source, msg = str(h.get("source") or ""), str(h.get("message") or "")
            if source == "IndexerSearchCheck" or (source == "IndexerStatusCheck" and msg.lower().startswith("all ")):
                none_searchable = True
            elif source in ("IndexerStatusCheck", "IndexerLongTermStatusCheck") and ":" in msg:
                names |= {n.strip().lower() for n in msg.split(":", 1)[1].split(",") if n.strip()}
        return set(), names, none_searchable

    async def test_all_indexers(self) -> list[tuple[str, bool, str]]:
        """Re-test every indexer (POST /api/v3/indexer/testall; the *arr re-enables the ones that pass).

        Returns (name, ok, short redacted error) per indexer. One request, never retried."""
        listed = await self.get("/api/v3/indexer") or []
        names: dict[int, str] = {}
        for item in listed if isinstance(listed, list) else []:
            if isinstance(item, dict) and item.get("id") is not None:
                name = str(item.get("name") or "").strip()
                if name.endswith(PROWLARR_SUFFIX):
                    name = name[: -len(PROWLARR_SUFFIX)].strip()
                names[int(item["id"])] = name or f"indexer {item['id']}"
        raw = await self.request("POST", "/api/v3/indexer/testall", json={},
                                 timeout=httpx.Timeout(TEST_ALL_TIMEOUT_S))
        out: list[tuple[str, bool, str]] = []
        for res in raw if isinstance(raw, list) else []:
            if not isinstance(res, dict):
                continue
            iid = int(res.get("id") or 0)
            ok = bool(res.get("isValid"))
            messages = [str(f.get("errorMessage") or "") for f in res.get("validationFailures") or []
                        if isinstance(f, dict)]
            error = "" if ok else redact("; ".join(m for m in messages if m) or "test failed", limit=120)
            out.append((names.get(iid) or f"indexer {iid}", ok, error))
        return out

    # -- health ----------------------------------------------------------------
    async def health(self) -> dict[str, Any]:
        """Never raises: {"service", "ok", "version", "issues", "error"}."""
        out: dict[str, Any] = {"service": self.service, "ok": False, "version": None, "issues": [], "error": None}
        if not self.configured:
            out["error"] = "not_configured"
            return out
        try:
            status = await self.get("/api/v3/system/status")
            out["version"] = (status or {}).get("version")
            issues = await self.get("/api/v3/health") or []
            out["issues"] = [
                {"source": i.get("source"), "type": i.get("type"), "message": i.get("message")}
                for i in issues if isinstance(i, dict)
            ]
            out["ok"] = True
        except ServiceError as e:
            out["error"] = e.code
        return out

    # -- add settings ------------------------------------------------------------
    async def quality_profile_id(self) -> int:
        """Configured profile id, or the first profile when the setting is 0."""
        if self._quality_profile_setting:
            return self._quality_profile_setting
        if self._quality_profile_id is None:
            profiles = await self.get("/api/v3/qualityprofile") or []
            if not profiles:
                raise ServiceError(self.service, "bad_response", "no quality profiles configured")
            self._quality_profile_id = int(profiles[0]["id"])
        return self._quality_profile_id

    async def root_folder_path(self) -> str:
        """Configured root folder, or the first root folder when the setting is empty."""
        if self._root_folder_setting:
            return self._root_folder_setting
        if self._root_folder is None:
            folders = await self.get("/api/v3/rootfolder") or []
            if not folders:
                raise ServiceError(self.service, "bad_response", "no root folders configured")
            self._root_folder = str(folders[0]["path"])
        return self._root_folder

    # -- search / grab -------------------------------------------------------------
    async def _releases(self, params: dict[str, Any]) -> list[ReleaseCandidate]:
        raw = await self.get("/api/v3/release", params=params, timeout=httpx.Timeout(SEARCH_TIMEOUT_S))
        return normalize_releases(raw)

    async def grab(self, guid: str, indexer_id: int) -> None:
        """POST the exact release. 404 -> ReleaseExpired (re-search and re-validate)."""
        try:
            await self.post("/api/v3/release", json={"guid": guid, "indexerId": int(indexer_id)},
                            timeout=httpx.Timeout(GRAB_TIMEOUT_S))
        except ServiceError as e:
            if e.status == 404:
                raise ReleaseExpired(self.service, e.message) from e
            raise

    async def _find_grab(self, path: str, params: dict[str, Any], guid: str) -> str | None:
        history = await self.get(path, params={**params, "eventType": "grabbed"})
        return grabbed_download_id(history, guid)

    async def _queue(self, params: dict[str, Any]) -> list[QueueItem]:
        return normalize_queue(await self.get("/api/v3/queue/details", params=params))

    async def remove_queue_item(self, download_id: str, *, blocklist: bool, arr_id: int | None = None) -> bool:
        """Remove a queue record AND its torrent (owner-approved cancel/alternative only).

        Matches `downloadId` case-insensitively. `arr_id` (movie/series id) narrows the
        lookup; without it the first page of the global queue is scanned. Returns False
        when the item is no longer in the queue (nothing to do). Always
        `skipRedownload=true`; `blocklist=true` stops the *arr from grabbing it again.
        """
        wanted = (download_id or "").lower()
        if not wanted:
            return False
        if arr_id:
            items = await self.queue_for(int(arr_id))
        else:
            items = normalize_queue(await self.get("/api/v3/queue", params={"pageSize": 500, "page": 1}))
        record = next((q for q in items if q.download_id.lower() == wanted and q.raw.get("id")), None)
        if record is None:
            return False
        await self.request(
            "DELETE", f"/api/v3/queue/{int(record.raw['id'])}", expect_json=False,
            params={"removeFromClient": "true", "blocklist": "true" if blocklist else "false",
                    "skipRedownload": "true"},
        )
        return True


class RadarrClient(ArrClient):
    service = "radarr"

    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None, retries: int = 2):
        super().__init__(
            settings.radarr_url, settings.radarr_api_key.get_secret_value(),
            quality_profile_id=settings.radarr_quality_profile_id, root_folder=settings.radarr_root_folder,
            timeout=settings.http_timeout_s, retries=retries, transport=transport,
        )

    # -- identity -------------------------------------------------------------------
    async def lookup(self, term: str) -> list[dict]:
        res = await self.get("/api/v3/movie/lookup", params={"term": term})
        return [m for m in (res or []) if isinstance(m, dict)]

    async def lookup_tmdb(self, tmdb_id: int) -> dict | None:
        res = await self.get("/api/v3/movie/lookup/tmdb", params={"tmdbId": int(tmdb_id)})
        if isinstance(res, list):  # some builds return an array
            res = res[0] if res else None
        return res if isinstance(res, dict) and res.get("tmdbId") else None

    async def get_by_tmdb(self, tmdb_id: int) -> dict | None:
        """The movie if it is already in the Radarr library."""
        res = await self.get("/api/v3/movie", params={"tmdbId": int(tmdb_id)})
        if isinstance(res, list):
            for m in res:
                if isinstance(m, dict) and m.get("id") and int(m.get("tmdbId") or 0) == int(tmdb_id):
                    return m
            return None
        return res if isinstance(res, dict) and res.get("id") else None

    async def add_movie(self, tmdb_id: int, *, lookup: dict | None = None) -> dict:
        """Add unmonitored, never search. An existing movie is returned unchanged."""
        existing = await self.get_by_tmdb(tmdb_id)
        if existing:
            return existing
        base = lookup if lookup and int(lookup.get("tmdbId") or 0) == int(tmdb_id) else await self.lookup_tmdb(tmdb_id)
        if not base:
            raise ServiceError(self.service, "not_found", f"tmdb {tmdb_id} not found by lookup")
        body = {k: v for k, v in base.items() if k not in ("id", "movieFile", "statistics")}
        body.update({
            "tmdbId": int(tmdb_id),
            "title": base.get("title"),
            "year": base.get("year"),
            "qualityProfileId": await self.quality_profile_id(),
            "rootFolderPath": await self.root_folder_path(),
            "monitored": False,
            "minimumAvailability": "released",
            "addOptions": {"searchForMovie": False, "monitor": "none"},
        })
        res = await self.post("/api/v3/movie", json=body)
        if not isinstance(res, dict) or not res.get("id"):
            raise ServiceError(self.service, "bad_response", "add movie returned no id")
        return res

    async def get_movie(self, movie_id: int) -> dict:
        return await self.get(f"/api/v3/movie/{int(movie_id)}") or {}

    async def get_movie_files(self, movie_id: int) -> list[str]:
        """Absolute file paths as Radarr reports them (container paths; map before touching disk)."""
        res = await self.get("/api/v3/moviefile", params={"movieId": int(movie_id)})
        paths = [str(f["path"]) for f in (res or []) if isinstance(f, dict) and f.get("path")]
        if not paths:  # fall back to the movie resource (older builds)
            mf = (await self.get_movie(movie_id)).get("movieFile") or {}
            if isinstance(mf, dict) and mf.get("path"):
                paths = [str(mf["path"])]
        return paths

    async def has_file(self, movie_id: int) -> bool:
        m = await self.get_movie(movie_id)
        stats = m.get("statistics") if isinstance(m.get("statistics"), dict) else {}
        return bool(m.get("hasFile")) or int(stats.get("movieFileCount") or 0) > 0

    # -- search / grab / correlate ------------------------------------------------------
    async def releases(self, movie_id: int) -> list[ReleaseCandidate]:
        return await self._releases({"movieId": int(movie_id)})

    async def find_grab(self, movie_id: int, guid: str) -> str | None:
        """downloadId (upper-case torrent hash as reported) of the grab of `guid`, or None."""
        return await self._find_grab("/api/v3/history/movie", {"movieId": int(movie_id)}, guid)

    async def queue_for(self, movie_id: int) -> list[QueueItem]:
        return await self._queue({"movieId": int(movie_id)})
