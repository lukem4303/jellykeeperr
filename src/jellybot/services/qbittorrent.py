"""qBittorrent WebUI API v2 client. Read-only: Jellykeeperr never adds, pauses or deletes torrents.

Auth modes:
* API key (qBittorrent 5.2+): `qbit_username` empty and `qbit_password` set ->
  the password is sent as `Authorization: Bearer <key>`;
* otherwise cookie login (`POST /api/v2/auth/login` with a `Referer` header);
  the session cookie (SID / QBT_SID_<port>) lives in the httpx cookie jar and a
  403 triggers exactly one re-login.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from ..config import Settings
from .base import BaseClient, ServiceError

_STATE_ALIASES = {"pauseddl": "stoppedDL", "pausedup": "stoppedUP"}
_INFINITE_ETA = 8640000


@dataclass(frozen=True, slots=True)
class TorrentInfo:
    hash: str  # lower-case
    progress: float  # 0..1
    dlspeed: int
    eta: int | None  # seconds; None when unknown/infinite
    state: str  # pausedDL/pausedUP normalized to stoppedDL/stoppedUP
    num_seeds: int
    amount_left: int
    name: str = ""


def normalize_state(state: str) -> str:
    return _STATE_ALIASES.get((state or "").lower(), state or "unknown")


def _text(v: Any) -> str | None:
    text = str(v).strip() if v is not None else ""
    return text or None


def _int(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


class QbitClient(BaseClient):
    service = "qbittorrent"

    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None, retries: int = 2):
        password = settings.qbit_password.get_secret_value()
        self.username = settings.qbit_username
        self._password = password
        self.api_key_mode = not settings.qbit_username and bool(password)
        headers = {"Referer": settings.qbit_url.rstrip("/")}
        if self.api_key_mode:
            headers["Authorization"] = f"Bearer {password}"
        super().__init__(settings.qbit_url, headers=headers, timeout=settings.http_timeout_s, retries=retries,
                         secrets=(password,), transport=transport)
        self._logged_in = False

    @property
    def cookie_mode(self) -> bool:
        return not self.api_key_mode and bool(self.username)

    async def login(self) -> None:
        resp = await self.request("POST", "/api/v2/auth/login", expect_json=False,
                                  data={"username": self.username, "password": self._password})
        if resp.text.strip().lower().startswith("fails"):
            raise ServiceError(self.service, "auth", "login rejected")
        self._logged_in = True

    async def _call(self, method: str, path: str, **kw: Any) -> Any:
        if self.cookie_mode and not self._logged_in:
            await self.login()
        try:
            return await self.request(method, path, **kw)
        except ServiceError as e:
            if e.code == "auth" and self.cookie_mode:
                self._logged_in = False
                await self.login()
                return await self.request(method, path, **kw)
            raise

    async def version(self) -> str:
        resp = await self._call("GET", "/api/v2/app/version", expect_json=False)
        return resp.text.strip()

    async def health(self) -> dict[str, Any]:
        out: dict[str, Any] = {"service": self.service, "ok": False, "version": None, "error": None}
        if not self.configured:
            out["error"] = "not_configured"
            return out
        try:
            out["version"] = await self.version()
            out["ok"] = True
        except ServiceError as e:
            out["error"] = e.code
        return out

    async def tunnel_state(self) -> dict[str, str | None]:
        """sync/maindata server_state -> {"connection_status", "external_ip"} (last_external_address_v4).
        Each value is None when empty or not reported. Transport and auth errors raise ServiceError."""
        res = await self._call("GET", "/api/v2/sync/maindata", params={"rid": 0})
        state = res.get("server_state") if isinstance(res, dict) else None
        if not isinstance(state, dict):
            state = {}
        return {"connection_status": _text(state.get("connection_status")),
                "external_ip": _text(state.get("last_external_address_v4"))}

    async def torrents(self, hashes: list[str] | tuple[str, ...]) -> dict[str, TorrentInfo]:
        """Torrent info keyed by the requested lower-case hash. Unknown hashes are simply absent.

        Hybrid (BitTorrent v1+v2) torrents: qBittorrent's id is the truncated v2 hash, while Radarr/Sonarr history
        may record the v1 info-hash. A hash not found by id is matched against infohash_v1 / infohash_v2 as well.
        """
        wanted = sorted({h.lower() for h in hashes if h})
        if not wanted:
            return {}
        res = await self._call("GET", "/api/v2/torrents/info", params={"hashes": "|".join(wanted)})
        out: dict[str, TorrentInfo] = {}
        for t in res or []:
            if isinstance(t, dict) and t.get("hash"):
                info = self._info(t)
                out[info.hash] = info
        missing = [h for h in wanted if h not in out]
        if missing:
            alias: dict[str, dict] = {}
            for t in await self._call("GET", "/api/v2/torrents/info") or []:
                if not isinstance(t, dict):
                    continue
                for key in ("infohash_v1", "infohash_v2"):
                    v = str(t.get(key) or "").lower()
                    if v:
                        alias[v] = t
                        alias[v[:40]] = t
            for h in missing:
                if h in alias:
                    out[h] = self._info(alias[h], key=h)
        return out

    @staticmethod
    def _info(t: dict, key: str | None = None) -> TorrentInfo:
        h = key or str(t["hash"]).lower()
        eta = _int(t.get("eta"), -1)
        try:
            progress = float(t.get("progress") or 0.0)
        except (TypeError, ValueError):
            progress = 0.0
        return TorrentInfo(
            hash=h, progress=max(0.0, min(1.0, progress)), dlspeed=_int(t.get("dlspeed")),
            eta=None if eta < 0 or eta >= _INFINITE_ETA else eta, state=normalize_state(str(t.get("state") or "")),
            num_seeds=_int(t.get("num_seeds")), amount_left=_int(t.get("amount_left")),
            name=str(t.get("name") or ""),
        )
