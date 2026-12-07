"""Prowlarr (API v1): health only. Never grab via Prowlarr (it bypasses *arr import)."""

from __future__ import annotations

from typing import Any

import httpx

from ..config import Settings
from .base import BaseClient, ServiceError

SEARCH_TIMEOUT_S = 90.0  # Prowlarr fans out to every indexer


class ProwlarrClient(BaseClient):
    service = "prowlarr"

    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None, retries: int = 2):
        key = settings.prowlarr_api_key.get_secret_value()
        super().__init__(settings.prowlarr_url, headers={"X-Api-Key": key, "Accept": "application/json"},
                         timeout=settings.http_timeout_s, retries=retries, secrets=(key,), transport=transport)

    async def search(self, query: str, categories: int) -> list[dict]:
        """Read-only GET /api/v1/search. Returns the raw result dicts (the pipeline filters and normalizes them)."""
        res = await self.get("/api/v1/search", params={"query": query, "type": "search",
                                                      "categories": int(categories), "limit": 100},
                             timeout=httpx.Timeout(SEARCH_TIMEOUT_S))
        return [r for r in (res or []) if isinstance(r, dict)]

    async def health(self) -> dict[str, Any]:
        """{"service", "ok", "version", "issues", "indexers_failing", "error"}; never raises."""
        out: dict[str, Any] = {"service": self.service, "ok": False, "version": None, "issues": [],
                               "indexers_failing": 0, "error": None}
        if not self.configured:
            out["error"] = "not_configured"
            return out
        try:
            status = await self.get("/api/v1/system/status") or {}
            out["version"] = status.get("version")
            issues = await self.get("/api/v1/health") or []
            out["issues"] = [{"source": i.get("source"), "type": i.get("type"), "message": i.get("message")}
                             for i in issues if isinstance(i, dict)]
            failing = await self.get("/api/v1/indexerstatus") or []
            out["indexers_failing"] = len([s for s in failing if isinstance(s, dict)])
            out["ok"] = True
        except ServiceError as e:
            out["error"] = e.code
        return out
