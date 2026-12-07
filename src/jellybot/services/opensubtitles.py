"""OpenSubtitles.com REST v1 client for the strict English SRT path.

* Searches English only, excluding machine/AI translations; params lower-case and
  alphabetically sorted (the API redirects otherwise; redirects are followed).
* `download()` sends `{file_id}` and nothing else: **never `sub_format`**, so the
  provider does not convert. The result is validated by extension and content
  by the caller (subtitles/srt.py) before anything is written.
* Quota: `remaining` / `reset_time_utc` from every download are tracked; 406 is
  treated as quota exhausted, 429 as rate limited (caller stops for this tick).
* Downloads are fetched with a separate HTTP client that carries no Api-Key/JWT,
  https only, bounded redirects, and a hard byte cap while streaming.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from ..config import Settings
from ..sanitize import register_secret
from .base import BaseClient, ServiceError

log = logging.getLogger(__name__)

DEFAULT_BASE = "https://api.opensubtitles.com/api/v1"
TOKEN_TTL_S = 23 * 3600
MAX_REDIRECTS = 3
QUOTA_FALLBACK_PAUSE_S = 6 * 3600


@dataclass(frozen=True, slots=True)
class SubtitleCandidate:
    file_id: int
    file_name: str | None
    language: str
    release: str
    hearing_impaired: bool = False
    from_trusted: bool = False
    download_count: int = 0
    files_count: int = 1
    machine_translated: bool = False
    ai_translated: bool = False
    foreign_parts_only: bool = False
    season: int | None = None
    episode: int | None = None
    tmdb_id: int | None = None
    imdb_id: int | None = None
    parent_tmdb_id: int | None = None
    parent_imdb_id: int | None = None
    moviehash_match: bool = False


@dataclass(frozen=True, slots=True)
class DownloadInfo:
    link: str
    file_name: str | None
    remaining: int | None
    reset_time_utc: str | None


@dataclass(slots=True)
class FilterResult:
    candidates: list[SubtitleCandidate]
    dropped: dict[str, int] = field(default_factory=dict)


def _int(v: Any) -> int | None:
    try:
        return int(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


def _imdb_num(v: str | int | None) -> int | None:
    if v is None:
        return None
    s = str(v).strip().lower()
    s = s.removeprefix("tt")
    return int(s) if s.isdigit() and int(s) > 0 else None


def parse_reset_time(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def parse_results(payload: Any) -> list[SubtitleCandidate]:
    out: list[SubtitleCandidate] = []
    data = payload.get("data") if isinstance(payload, dict) else None
    for item in data or []:
        a = item.get("attributes") if isinstance(item, dict) else None
        if not isinstance(a, dict):
            continue
        files = [f for f in a.get("files") or [] if isinstance(f, dict)]
        file_id = _int(files[0].get("file_id")) if files else None
        if file_id is None:
            continue
        fd = a.get("feature_details") if isinstance(a.get("feature_details"), dict) else {}
        out.append(SubtitleCandidate(
            file_id=file_id,
            file_name=(str(files[0]["file_name"]) if files[0].get("file_name") else None),
            language=str(a.get("language") or "").lower(),
            release=str(a.get("release") or ""),
            hearing_impaired=bool(a.get("hearing_impaired")),
            from_trusted=bool(a.get("from_trusted")),
            download_count=_int(a.get("download_count")) or 0,
            files_count=len(files),
            machine_translated=bool(a.get("machine_translated")),
            ai_translated=bool(a.get("ai_translated")),
            foreign_parts_only=bool(a.get("foreign_parts_only")),
            season=_int(fd.get("season_number")),
            episode=_int(fd.get("episode_number")),
            tmdb_id=_int(fd.get("tmdb_id")),
            imdb_id=_imdb_num(fd.get("imdb_id")),
            parent_tmdb_id=_int(fd.get("parent_tmdb_id")),
            parent_imdb_id=_imdb_num(fd.get("parent_imdb_id")),
            moviehash_match=bool(a.get("moviehash_match")),
        ))
    return out


_TOKEN = re.compile(r"[a-z0-9]+")


def release_similarity(a: str | None, b: str | None) -> float:
    """Jaccard similarity of lower-case alnum tokens (+ small bonus for the same release group)."""
    ta, tb = set(_TOKEN.findall((a or "").lower())), set(_TOKEN.findall((b or "").lower()))
    if not ta or not tb:
        return 0.0
    score = len(ta & tb) / len(ta | tb)
    ga, gb = (a or "").rsplit("-", 1), (b or "").rsplit("-", 1)
    if len(ga) == 2 and len(gb) == 2 and ga[1].strip().lower() == gb[1].strip().lower() != "":
        score += 0.2
    return min(score, 1.0)


def _feature_mismatch(c: SubtitleCandidate, *, season: int | None, tmdb_id: int | None, imdb_id: str | int | None,
                      parent_tmdb_id: int | None, parent_imdb_id: str | int | None) -> bool:
    """Compare by the same key the search used (tmdb first, then imdb); only when both sides know the id."""
    if season is not None:
        if parent_tmdb_id:
            return bool(c.parent_tmdb_id and c.parent_tmdb_id != parent_tmdb_id)
        want = _imdb_num(parent_imdb_id)
        return bool(want and c.parent_imdb_id and c.parent_imdb_id != want)
    if tmdb_id:
        return bool(c.tmdb_id and c.tmdb_id != tmdb_id)
    want = _imdb_num(imdb_id)
    return bool(want and c.imdb_id and c.imdb_id != want)


def filter_candidates(
    cands: list[SubtitleCandidate], *, release_title: str | None = None, language: str = "en",
    season: int | None = None, episode: int | None = None, tmdb_id: int | None = None,
    imdb_id: str | int | None = None, parent_tmdb_id: int | None = None,
    parent_imdb_id: str | int | None = None,
) -> FilterResult:
    """Drop anything not provably an English, single-file, original .srt for this exact feature,
    then rank: exact moviehash match first, then trusted, non-HI, release similarity, download count
    (file_id for determinism)."""
    dropped: dict[str, int] = {}
    kept: list[SubtitleCandidate] = []

    def drop(reason: str) -> None:
        dropped[reason] = dropped.get(reason, 0) + 1

    seen: set[int] = set()
    for c in cands:
        if c.file_id in seen:
            drop("duplicate")
        elif c.language != language:
            drop("language")
        elif c.machine_translated or c.ai_translated:
            drop("translated")
        elif c.foreign_parts_only:
            drop("foreign_parts_only")
        elif c.files_count != 1:
            drop("multi_cd")
        elif not c.file_name:
            drop("no_file_name")  # extension cannot be validated -> never downloaded
        elif not c.file_name.lower().endswith(".srt"):
            drop("not_srt")
        elif season is not None and (c.season != season or c.episode != episode):
            drop("episode_mismatch")
        elif _feature_mismatch(c, season=season, tmdb_id=tmdb_id, imdb_id=imdb_id, parent_tmdb_id=parent_tmdb_id,
                               parent_imdb_id=parent_imdb_id):
            drop("feature_mismatch")
        else:
            kept.append(c)
        seen.add(c.file_id)

    def key(c: SubtitleCandidate) -> tuple:
        sim = round(release_similarity(c.release, release_title) * 4) / 4  # coarse buckets
        return (not c.moviehash_match, not c.from_trusted, c.hearing_impaired, -sim, -c.download_count, c.file_id)

    kept.sort(key=key)
    return FilterResult(kept, dropped)


Resolver = Callable[[str], Awaitable[list[str]]]
"""host -> resolved IP addresses. Injected in tests so no real DNS is ever queried."""


async def resolve_host(host: str) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def is_public_address(addr: str) -> bool:
    """False for private, loopback, link-local, multicast, reserved, unspecified and other non-global addresses."""
    try:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved \
            or ip.is_unspecified:
        return False
    return ip.is_global


async def _check_link(url: str, resolver: Resolver | None = None) -> None:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host or host == "localhost" or host.endswith(".local"):
        raise ServiceError("opensubtitles", "bad_response", "download link refused")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ServiceError("opensubtitles", "bad_response", "download link refused (ip literal)")
    try:
        addrs = await (resolver or resolve_host)(host)
    except OSError as e:
        raise ServiceError("opensubtitles", "unreachable", "download host did not resolve") from e
    if not addrs or not all(is_public_address(a) for a in addrs):
        raise ServiceError("opensubtitles", "bad_response", "download link refused (non-public address)")


def _api_base_from(value: str | None) -> str | None:
    """Login returns `base_url` (usually a bare host). Accept only an opensubtitles.com https host."""
    if not value:
        return None
    v = value.strip()
    parts = urlsplit(v if "://" in v else f"https://{v}")
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not (host == "opensubtitles.com" or host.endswith(".opensubtitles.com")):
        return None
    return f"https://{host}/api/v1"


class OpenSubtitlesClient(BaseClient):
    service = "opensubtitles"

    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], float] = time.time, min_interval_s: float = 0.25,
                 resolver: Resolver | None = None):
        key = settings.opensubtitles_api_key.get_secret_value()
        password = settings.opensubtitles_password.get_secret_value()
        ua = settings.opensubtitles_user_agent or "Jellybot v0.1"
        super().__init__(
            DEFAULT_BASE, headers={"Api-Key": key, "User-Agent": ua, "Accept": "application/json"},
            timeout=settings.http_timeout_s, retries=0, secrets=(key, password), transport=transport,
            follow_redirects=True,
        )
        self._key = key
        self._username = settings.opensubtitles_username
        self._password = password
        self._clock = clock
        self._resolve = resolver  # None = real getaddrinfo (tests inject a fake)
        self._min_interval = min_interval_s
        self._last_call = 0.0
        self._pace_lock = asyncio.Lock()
        self._api = DEFAULT_BASE
        self._token: str | None = None
        self._token_exp = 0.0
        self.remaining: int | None = None
        self.reset_at: float | None = None
        self._dl = httpx.AsyncClient(headers={"User-Agent": ua}, timeout=httpx.Timeout(settings.http_timeout_s),
                                     transport=transport, follow_redirects=False)

    @property
    def configured(self) -> bool:
        return bool(self._key)

    async def aclose(self) -> None:
        await super().aclose()
        await self._dl.aclose()

    async def _pace(self) -> None:
        if self._min_interval <= 0:
            return
        async with self._pace_lock:
            wait = self._last_call + self._min_interval - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_call = time.monotonic()

    # --- auth -------------------------------------------------------------------
    async def login(self, *, force: bool = False) -> str | None:
        """Return a cached JWT (≈23 h), logging in if needed. None when no account is configured."""
        if not (self._username and self._password):
            return None
        if self._token and not force and self._clock() < self._token_exp:
            return self._token
        await self._pace()
        data = await self.post(f"{DEFAULT_BASE}/login", json={"username": self._username, "password": self._password})
        token = data.get("token") if isinstance(data, dict) else None
        if not token or not isinstance(token, str):
            raise ServiceError(self.service, "auth", "login returned no token")
        register_secret(token)
        self._token, self._token_exp = token, self._clock() + TOKEN_TTL_S
        self._api = _api_base_from(data.get("base_url")) or DEFAULT_BASE
        return token

    # --- search -----------------------------------------------------------------
    async def _search(self, params: dict[str, Any], moviehash: str | None = None) -> list[SubtitleCandidate]:
        params = {**params, "languages": "en", "machine_translated": "exclude", "ai_translated": "exclude"}
        if moviehash:  # ranking hint only: exact-hash matches are sorted first by filter_candidates
            params["moviehash"] = moviehash
        q = sorted((k.lower(), str(v).lower()) for k, v in params.items() if v is not None)
        await self._pace()
        return parse_results(await self.get(f"{self._api}/subtitles", params=q))

    async def search_movie(self, *, tmdb_id: int | None = None, imdb_id: str | int | None = None,
                           moviehash: str | None = None) -> list[SubtitleCandidate]:
        if tmdb_id:
            return await self._search({"tmdb_id": int(tmdb_id)}, moviehash)
        if _imdb_num(imdb_id):
            return await self._search({"imdb_id": _imdb_num(imdb_id)}, moviehash)
        raise ValueError("tmdb_id or imdb_id required")

    async def search_episode(self, *, season: int, episode: int, parent_tmdb_id: int | None = None,
                             parent_imdb_id: str | int | None = None,
                             moviehash: str | None = None) -> list[SubtitleCandidate]:
        base: dict[str, Any] = {"season_number": int(season), "episode_number": int(episode)}
        if parent_tmdb_id:
            base["parent_tmdb_id"] = int(parent_tmdb_id)
        elif _imdb_num(parent_imdb_id):
            base["parent_imdb_id"] = _imdb_num(parent_imdb_id)
        else:
            raise ValueError("parent_tmdb_id or parent_imdb_id required")
        return await self._search(base, moviehash)

    # --- download ---------------------------------------------------------------
    def _record_quota(self, remaining: int | None, reset_time: str | None) -> None:
        if remaining is None:
            return
        self.remaining = remaining
        if remaining <= 0:
            self.reset_at = parse_reset_time(reset_time) or (self._clock() + QUOTA_FALLBACK_PAUSE_S)

    async def download(self, file_id: int) -> DownloadInfo:
        """POST /download with `{file_id}` only (never `sub_format`). Consumes provider quota."""
        body = {"file_id": int(file_id)}
        assert set(body) == {"file_id"} and "sub_format" not in body
        for attempt in range(2):
            token = await self.login(force=attempt > 0)
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            await self._pace()
            try:
                data = await self.post(f"{self._api}/download", json=body, headers=headers)
            except ServiceError as e:
                if e.code == "auth" and token and attempt == 0:
                    self._token = None
                    continue
                if e.status == 406:  # "download limit reached"
                    self._record_quota(0, None)
                    raise ServiceError(self.service, "quota_exhausted", e.message, 406) from e
                raise
            break
        if not isinstance(data, dict) or not isinstance(data.get("link"), str):
            raise ServiceError(self.service, "bad_response", "download returned no link")
        remaining = _int(data.get("remaining"))
        reset = data.get("reset_time_utc") or None
        self._record_quota(remaining, reset if isinstance(reset, str) else None)
        await _check_link(data["link"], self._resolve)
        fn = data.get("file_name")
        return DownloadInfo(link=data["link"], file_name=fn if isinstance(fn, str) and fn else None,
                            remaining=remaining, reset_time_utc=reset if isinstance(reset, str) else None)

    async def fetch(self, link: str, *, max_bytes: int) -> bytes:
        """GET the temporary download link (no credentials sent), aborting above `max_bytes`."""
        url = link
        for _ in range(MAX_REDIRECTS + 1):
            await _check_link(url, self._resolve)
            try:
                async with self._dl.stream("GET", url) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                        url = urljoin(url, resp.headers["location"])
                        continue
                    if resp.status_code == 429:
                        raise ServiceError(self.service, "rate_limited", "", 429)
                    if resp.status_code >= 400:
                        raise ServiceError(self.service, f"http_{resp.status_code}", "", resp.status_code)
                    declared = _int(resp.headers.get("content-length"))
                    if declared is not None and declared > max_bytes:
                        raise ServiceError(self.service, "too_large", "")
                    buf = bytearray()
                    async for chunk in resp.aiter_bytes():
                        buf += chunk
                        if len(buf) > max_bytes:
                            raise ServiceError(self.service, "too_large", "")
                    return bytes(buf)
            except httpx.TimeoutException as e:
                raise ServiceError(self.service, "timeout", str(e)) from e
            except httpx.TransportError as e:
                raise ServiceError(self.service, "unreachable", str(e)) from e
        raise ServiceError(self.service, "bad_response", "too many redirects")
