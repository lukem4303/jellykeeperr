"""Bazarr client — read-only status.

Bazarr cannot enforce SRT-only (it converts by default), so Jellykeeperr never asks it
to search or download. The only non-GET call allowed is the optional disk scan
(`PATCH …?action=scan-disk`), and only when `bazarr_scan_after_write` is set.
"""

from __future__ import annotations

from typing import Any

import httpx

from ..config import Settings
from .base import BaseClient, ServiceError

_ALLOWED_PATCH_PATHS = frozenset({"/api/movies", "/api/series"})


def _rows(payload: Any) -> list[dict]:
    data = payload.get("data") if isinstance(payload, dict) else payload
    return [r for r in data or [] if isinstance(r, dict)] if isinstance(data, list) else []


def has_english_srt(subtitles: Any) -> bool:
    """True if Bazarr lists a full (non-forced) English external .srt."""
    for s in subtitles or []:
        if not isinstance(s, dict):
            continue
        path = s.get("path")
        if (str(s.get("code2") or "").lower() == "en" and isinstance(path, str)
                and path.lower().endswith(".srt") and not s.get("forced")):
            return True
    return False


class BazarrClient(BaseClient):
    service = "bazarr"

    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None):
        key = settings.bazarr_api_key.get_secret_value()
        super().__init__(settings.bazarr_url, headers={"X-API-KEY": key, "Accept": "application/json"},
                         timeout=settings.http_timeout_s, retries=1, secrets=(key,), transport=transport)
        self._scan_enabled = settings.bazarr_scan_after_write
        self._status_enabled = settings.bazarr_status_enabled

    @property
    def enabled(self) -> bool:
        return self.configured and self._status_enabled

    async def request(self, method: str, path: str, **kw: Any) -> Any:
        """Read-only guard: GET anything under /api; PATCH only scan-disk on movies/series."""
        m = method.upper()
        if m == "PATCH":
            params = dict(kw.get("params") or {})
            if path not in _ALLOWED_PATCH_PATHS or params.get("action") != "scan-disk":
                raise ServiceError(self.service, "forbidden", "only scan-disk may be PATCHed")
        elif m != "GET":
            raise ServiceError(self.service, "forbidden", f"{m} not allowed (read-only client)")
        return await super().request(method, path, **kw)

    async def movie_subtitles(self, radarr_id: int) -> list[dict]:
        rows = _rows(await self.get("/api/movies", params={"radarrid[]": int(radarr_id)}))
        for r in rows:
            if _int(r.get("radarrId")) in (None, int(radarr_id)):
                return [s for s in r.get("subtitles") or [] if isinstance(s, dict)]
        return []

    async def has_english_srt_movie(self, radarr_id: int) -> bool:
        return has_english_srt(await self.movie_subtitles(radarr_id))

    async def episodes_english_srt(self, series_id: int) -> set[int]:
        """Sonarr episode ids for which Bazarr lists a full English .srt."""
        rows = _rows(await self.get("/api/episodes", params={"seriesid[]": int(series_id)}))
        out: set[int] = set()
        for r in rows:
            eid = _int(r.get("sonarrEpisodeId"))
            if eid is not None and has_english_srt(r.get("subtitles")):
                out.add(eid)
        return out

    async def scan_disk_movie(self, radarr_id: int) -> bool:
        if not (self._scan_enabled and self.configured):
            return False
        await self.request("PATCH", "/api/movies", params={"radarrid": int(radarr_id), "action": "scan-disk"})
        return True

    async def scan_disk_series(self, series_id: int) -> bool:
        if not (self._scan_enabled and self.configured):
            return False
        await self.request("PATCH", "/api/series", params={"seriesid": int(series_id), "action": "scan-disk"})
        return True


def _int(v: Any) -> int | None:
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None
