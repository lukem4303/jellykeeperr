"""Jellyfin client: library presence + episode counts. Read-only.

Auth: `Authorization: MediaBrowser Token="<key>"` (Jellyfin 12.x disables the
legacy X-Emby-Token header by default). There is no provider-id filter, so
items are found by `searchTerm` and matched on `ProviderIds` (keys compared
case-insensitively, values are strings).
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

import httpx

from ..config import Settings
from .base import BaseClient, ServiceError


def norm_title(title: str | None) -> str:
    """casefold, strip accents and punctuation, '&' -> 'and', collapse whitespace."""
    s = unicodedata.normalize("NFKD", title or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).casefold().replace("&", " and ")
    s = re.sub(r"[^\w\s]|_", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def provider_id(item: dict, key: str) -> str | None:
    ids = item.get("ProviderIds") if isinstance(item.get("ProviderIds"), dict) else {}
    for k, v in ids.items():
        if str(k).lower() == key.lower() and v not in (None, ""):
            return str(v).strip()
    return None


class JellyfinClient(BaseClient):
    service = "jellyfin"

    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None, retries: int = 2):
        key = settings.jellyfin_api_key.get_secret_value()
        super().__init__(settings.jellyfin_url, headers={"Authorization": f'MediaBrowser Token="{key}"',
                                                         "Accept": "application/json"},
                         timeout=settings.http_timeout_s, retries=retries, secrets=(key,), transport=transport)

    async def health(self) -> dict[str, Any]:
        out: dict[str, Any] = {"service": self.service, "ok": False, "version": None, "error": None}
        if not self.configured:
            out["error"] = "not_configured"
            return out
        try:
            info = await self.get("/System/Info/Public") or {}
            out["version"] = info.get("Version")
            out["ok"] = True
        except ServiceError as e:
            out["error"] = e.code
        return out

    async def _search(self, item_type: str, title: str) -> list[dict]:
        res = await self.get("/Items", params={
            "recursive": "true", "includeItemTypes": item_type, "searchTerm": title,
            "fields": "ProviderIds,Path", "limit": 50,
        }) or {}
        items = res.get("Items") if isinstance(res, dict) else None
        return [i for i in (items or []) if isinstance(i, dict)]

    async def find_movie(self, tmdb_id: int | None, title: str, year: int | None = None) -> dict | None:
        """Movie item matched by TMDB id; without an id, by exact normalized title (+ year when given)."""
        items = await self._search("Movie", title)
        if tmdb_id:
            for i in items:
                if provider_id(i, "Tmdb") == str(tmdb_id):
                    return i
            return None
        for i in items:
            if norm_title(i.get("Name")) == norm_title(title) and (year is None or i.get("ProductionYear") == year):
                return i
        return None

    async def find_series(self, *, title: str, tvdb_id: int | None = None, tmdb_id: int | None = None) -> dict | None:
        items = await self._search("Series", title)
        if tvdb_id or tmdb_id:
            for i in items:
                if tvdb_id and provider_id(i, "Tvdb") == str(tvdb_id):
                    return i
                if tmdb_id and provider_id(i, "Tmdb") == str(tmdb_id):
                    return i
            return None
        for i in items:
            if norm_title(i.get("Name")) == norm_title(title):
                return i
        return None

    async def episode_present(self, series_item_id: str, season: int, episode: int) -> bool:
        """Jellyfin lists episode `episode` of `season` (on disk: isMissing=false)."""
        res = await self.get(f"/Shows/{series_item_id}/Episodes",
                             params={"season": int(season), "isMissing": "false", "fields": "Path"}) or {}
        items = res.get("Items") if isinstance(res, dict) else None
        return any(isinstance(i, dict) and i.get("IndexNumber") == int(episode)
                   and i.get("ParentIndexNumber") in (None, int(season)) for i in items or [])

    async def season_episode_numbers(self, series_item_id: str, season: int) -> list[int]:
        """Sorted episode numbers of `season` that exist on disk (isMissing=false)."""
        res = await self.get(f"/Shows/{series_item_id}/Episodes",
                             params={"season": int(season), "isMissing": "false", "fields": "Path"}) or {}
        items = res.get("Items") if isinstance(res, dict) else None
        numbers = {int(i["IndexNumber"]) for i in items or [] if isinstance(i, dict)
                   and isinstance(i.get("IndexNumber"), int) and i.get("ParentIndexNumber") in (None, int(season))}
        return sorted(numbers)

    async def episode_count(self, series_item_id: str, season: int) -> int:
        """Episodes of `season` that exist on disk (isMissing=false)."""
        res = await self.get(f"/Shows/{series_item_id}/Episodes",
                             params={"season": int(season), "isMissing": "false", "fields": "Path"}) or {}
        items = res.get("Items")
        if isinstance(items, list):
            return len([i for i in items if isinstance(i, dict)
                        and (i.get("ParentIndexNumber") in (None, int(season)))])
        try:
            return int(res.get("TotalRecordCount") or 0)
        except (TypeError, ValueError):
            return 0
