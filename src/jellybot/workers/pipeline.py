"""Acquisition pipeline, search-first (docs/REQUEST_FLOW.md). Zero LLM calls.

States handled here:

* RESOLVING  - identity lookup (read-only *arr lookup) -> SEARCHING, or identity choice / failure.
* SEARCHING  - Prowlarr search (read-only), indexer filter, identity check, policy ranking -> one REQUEST card
               (AWAITING_APPROVAL) or EXCEPTION cards (AWAITING_EXCEPTION). Nothing is written to the *arr here.
* GRABBING   - only after the owner approved one exact release (kv `approved_release:<id>`): fresh VPN check,
               add the title unmonitored, find the approved release in the *arr, grab exactly it. Not found or
               materially changed -> search again and re-propose, never grab a different release.

Approved RETRY / ALTERNATIVE approvals are applied in `_process_approvals`. `POST /api/v3/release` happens only
in `_grab`, which is only reachable from `_grab_approved`.

Safety rules kept from earlier reviews:
* `release_guid` is persisted *before* POST /release; a later attempt first looks for a `grabbed` history record
  of that guid and adopts it instead of grabbing again (at-most-once).
* Unknown grab outcome (timeout, 5xx, unreadable answer): `grab_pending:<id>` is set; for GRAB_WINDOW_S the request
  is only polled through history. After the window the uncertain guid is excluded and the search runs again.
* Every transition is a compare-and-set (`expect=`); StaleState = someone else moved the request -> skip.
* Service errors: retried with backoff; after max_retries SERVICE_UNREACHABLE event (and FAILED where allowed).
  GRABBING never fails on service errors (a VPN outage must not discard an approval); it backs off and alerts.
* Non-service exceptions: counted per request; after max_retries the request fails with error_code internal_error.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from .. import policy as policy_mod
from ..core import Core, supersede_proposals
from ..db import RequestRow, StaleState
from ..dispatcher.events import emit
from ..indexers import healed_alert_text, indexer_summary_lines
from ..models import (
    TERMINAL_STATES,
    ApprovalKind,
    EventCode,
    MediaType,
    RankedCandidate,
    ReleaseCandidate,
    Severity,
    episode_code,
)
from ..models import (
    RequestState as S,
)
from ..sanitize import redact
from ..services.base import ServiceError
from ..services.jellyfin import JellyfinClient, norm_title
from ..services.normalize import normalize_prowlarr
from ..services.radarr import GRAB_WINDOW_S, RadarrClient, ReleaseExpired
from ..services.sonarr import SonarrClient
from ..state_machine import APPROVAL_STATES, can_transition
from ..vpn import mask_ip

log = logging.getLogger(__name__)

ACTOR = "system:pipeline"
GiB = 1024**3
MAX_IDENTITY_OPTIONS = 5
MAX_EXCEPTION_OPTIONS = 3
GRAB_RETRY_CAP_S = 600.0  # GRABBING service-error backoff ceiling (never fails the request)
SIZE_TOLERANCE = 0.01  # |size difference| <= 1 % counts as the same release
MOVIE_CATEGORY = 2000  # Newznab/Torznab categories used by Prowlarr search
TV_CATEGORY = 5000


async def wait_any(*events: asyncio.Event, timeout: float) -> None:
    """Return when any event is set or after `timeout` seconds."""
    tasks = [asyncio.ensure_future(e.wait()) for e in events]
    try:
        await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()


def human_size(n: int) -> str:
    return f"{n / GiB:.2f} GiB" if n >= GiB else f"{n / 1024**2:.0f} MiB"


def _gb(n: float) -> str:
    return f"{n / GiB:g} GB"


# --- identity -------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class Identity:
    title: str
    year: int | None
    tmdb_id: int | None = None
    tvdb_id: int | None = None
    imdb_id: str | None = None
    raw: dict = field(default_factory=dict, compare=False, repr=False)

    def as_payload(self) -> dict:
        return {"title": self.title, "year": self.year, "tmdb_id": self.tmdb_id, "tvdb_id": self.tvdb_id,
                "imdb_id": self.imdb_id}


def _opt_int(v: Any) -> int | None:
    try:
        i = int(v)
    except (TypeError, ValueError):
        return None
    return i or None


def identity_from_lookup(d: dict) -> Identity:
    return Identity(title=str(d.get("title") or ""), year=_opt_int(d.get("year")), tmdb_id=_opt_int(d.get("tmdbId")),
                    tvdb_id=_opt_int(d.get("tvdbId")), imdb_id=d.get("imdbId") or None, raw=d)


def match_identity(media_type: MediaType, title: str, year: int | None,
                   candidates: list[Identity]) -> tuple[Identity | None, list[Identity]]:
    """Returns (confident match, plausible candidates).

    Confident = exactly one candidate with the exact normalized title and, for
    movies, the exact year when the request has one. TV: the request year may
    be a season year, so a single exact-title match is confident even when the
    show's start year differs.
    """
    key = "tmdb_id" if media_type is MediaType.MOVIE else "tvdb_id"
    seen: set[int] = set()
    cands: list[Identity] = []
    for c in candidates:
        cid = getattr(c, key)
        if cid and cid not in seen and c.title:
            seen.add(cid)
            cands.append(c)
    want = norm_title(title)
    exact = [c for c in cands if norm_title(c.title) == want]
    if year is not None:
        conf = [c for c in exact if c.year == year] if media_type is MediaType.MOVIE else \
            [c for c in exact if c.year in (None, year)]
    else:
        conf = exact
    if len(conf) == 1:
        return conf[0], []
    if not conf and media_type is MediaType.TV and len(exact) == 1:
        return exact[0], []
    if len(conf) > 1:
        return None, conf[:MAX_IDENTITY_OPTIONS]

    def plausible(c: Identity) -> bool:
        n = norm_title(c.title)
        if not n or not want:
            return False
        title_ok = n == want or f" {want} " in f" {n} " or f" {n} " in f" {want} "
        year_ok = year is None or c.year is None or abs(c.year - year) <= 1
        return title_ok and year_ok

    return None, [c for c in cands if plausible(c)][:MAX_IDENTITY_OPTIONS]


# --- search results: indexer filter and identity check ------------------------------------

# Words that may follow the title in a release name (year, season tag, quality, source).
_TITLE_NEXT = re.compile(
    r"^(?:(?:19|20)\d{2}|s\d{1,2}(?:e\d{1,3})?|season|complete|\d{3,4}[pi]|4k|uhd|web|webdl|webrip|bluray|bdrip|brrip|"
    r"hdtv|dvdrip|remux)$"
)


def title_matches(release_title: str, canonical: str) -> bool:
    """Normalized words of the canonical title are the first words of the release name, and the next word (if any)
    is a year, season, quality or source tag. 'Nosferatu' matches 'Nosferatu.1922.1080p'; it does not match 'Nosferatu Part Two'."""
    want = norm_title(canonical).split()
    have = norm_title(release_title).split()
    if not want or have[: len(want)] != want:
        return False
    rest = have[len(want):]
    return not rest or bool(_TITLE_NEXT.match(rest[0]))


def _imdb_num(value: object) -> int | None:
    """IMDb id as a number: indexers report `tt0013442`, `0013442` or 13442 for the same title; 0/blank = None."""
    s = str(value or "").strip().lower().removeprefix("tt")
    return (int(s) or None) if s.isdigit() else None


def identity_ok(req: RequestRow, raw: dict, rc: ReleaseCandidate) -> bool:
    """Hard identity check of one search result against the request.

    Ids reported by the indexer win when both sides have them (mismatch = excluded). Otherwise the release name must
    carry the canonical title and, for movies, the request year (a release without a parsable year is excluded).
    """
    canonical = req.canonical_title or req.title
    if req.media_type == MediaType.MOVIE.value:
        tmdb = _opt_int(raw.get("tmdbId"))
        if tmdb and req.tmdb_id:
            return tmdb == int(req.tmdb_id)
        imdb = _imdb_num(raw.get("imdbId"))
        if imdb and req.imdb_id:
            return imdb == _imdb_num(req.imdb_id)
        return title_matches(rc.title, canonical) and rc.year is not None and rc.year == req.year
    tvdb = _opt_int(raw.get("tvdbId"))
    if tvdb and req.tvdb_id:
        return tvdb == int(req.tvdb_id)
    return title_matches(rc.title, canonical)


def _size_close(actual: int, approved: int) -> bool:
    if approved <= 0:
        return actual == approved
    return abs(actual - approved) <= SIZE_TOLERANCE * approved


_SOURCE_LABEL = {"webdl": "WEB-DL", "bluray": "BluRay", "webrip": "WEBRip"}
_CODEC_LABEL = {"hevc": "HEVC", "h264": "H.264", "av1": "AV1"}


def policy_checks(c: ReleaseCandidate, p: policy_mod.Policy) -> list[dict]:
    """Rule-by-rule result for the card: {label, ok}. Exceptions show the failing ones with ok=False."""
    out = [{"label": f"{c.resolution}p" if c.resolution else "resolution unknown",
            "ok": c.resolution == p.resolution}]
    out.append({"label": _CODEC_LABEL.get(c.codec.value, c.codec.value), "ok": c.codec.value in p.codecs})
    if p.media_type is MediaType.MOVIE:
        out.append({"label": f"< {_gb(p.movie_max_bytes)}", "ok": c.size_bytes < p.movie_max_bytes})
    elif p.single_episode:
        out.append({"label": f"<= {_gb(p.tv_max_episode_bytes)} episode",
                    "ok": 0 < c.size_bytes <= p.tv_max_episode_bytes})
        out.append({"label": "single episode", "ok": c.episode_numbers == (p.expected_episode,) and not c.full_season})
    else:
        out.append({"label": f"<= {_gb(p.tv_max_season_bytes)} season",
                    "ok": 0 < c.size_bytes <= p.tv_max_season_bytes})
        out.append({"label": "season pack", "ok": c.full_season or not p.require_full_season})
    src = (c.source or "").lower()
    out.append({"label": _SOURCE_LABEL.get(src, src or "source unknown"), "ok": src in p.sources})
    out.append({"label": f"≥ {p.min_seeders} seeds", "ok": c.seeders is not None and c.seeders >= p.min_seeders})
    return out


# --- worker ------------------------------------------------------------------------------

@dataclass(slots=True)
class SearchResult:
    candidates: list[ReleaseCandidate]
    raw: dict[str, dict]  # guid -> Prowlarr result
    results: int  # everything Prowlarr returned
    ignored_indexer: int  # not an indexer the target *arr uses
    ignored_identity: int  # wrong title/year/id
    indexers: dict | None = None  # {"arr", "working", "down", "results": {indexer: n}, "unused": {indexer: n}}

    def summary(self) -> dict:
        out = {"results": self.results, "ignored_indexer": self.ignored_indexer,
               "ignored_identity": self.ignored_identity}
        if self.indexers:
            out["indexers"] = self.indexers
        return out


class PipelineWorker:
    def __init__(self, core: Core, radarr: RadarrClient | None, sonarr: SonarrClient | None,
                 jellyfin: JellyfinClient | None = None, *,
                 grab_poll_delays: tuple[float, ...] = (0.5, 1, 2, 3, 5, 8, 10), vpn: Any = None,
                 prowlarr: Any = None):
        self.core = core
        self.repo = core.repo
        self.s = core.s
        self.vpn = vpn  # VpnMonitor: checked fresh before every grab (never cached); None = no VPN check
        self.radarr = radarr
        self.sonarr = sonarr
        self.jellyfin = jellyfin
        self.prowlarr = prowlarr  # ProwlarrClient: the only search source (read-only)
        self.grab_poll_delays = grab_poll_delays  # ~30 s of history polling after a grab
        self._not_before: dict[int, float] = {}
        self._approval_errors: dict[str, int] = {}
        self._errors: dict[int, int] = {}  # consecutive non-service exceptions per request (reset on success)

    # -- loop ------------------------------------------------------------------------------
    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self.core.wake.pipeline.clear()
            try:
                await self.tick()
            except Exception:
                log.exception("pipeline tick failed")
            await wait_any(stop, self.core.wake.pipeline, timeout=self.s.monitor_interval_s)

    async def tick(self) -> None:
        await self._process_approvals()
        now = time.time()
        for req in await self.repo.list_by_state((S.RESOLVING.value, S.SEARCHING.value, S.GRABBING.value)):
            if self._not_before.get(req.id, 0) > now:
                continue
            handler = {S.RESOLVING: self._resolve, S.SEARCHING: self._search,
                       S.GRABBING: self._grab_approved}[req.state_enum]
            await self._guarded(req, lambda h=handler, r=req: h(r))

    async def _guarded(self, req: RequestRow, fn: Callable[[], Awaitable[Any]]) -> bool:
        """Run one unit of work. Returns True when the retry budget is exhausted (service error or
        repeated internal error) and the request was failed or left for the owner."""
        try:
            await fn()
        except StaleState as e:
            log.info("%s moved on (%s); skipping", req.public_id, e)
        except ServiceError as e:
            exhausted = await self._service_error(
                req.id, e, can_fail=req.state_enum in (S.RESOLVING, S.SEARCHING))
            if exhausted and req.state_enum is S.GRABBING:
                self._not_before[req.id] = time.time() + GRAB_RETRY_CAP_S
            return exhausted
        except Exception:
            log.exception("pipeline error on %s", req.public_id)
            return await self._generic_error(req)
        else:
            self._not_before.pop(req.id, None)
            self._errors.pop(req.id, None)
        return False

    async def _generic_error(self, req: RequestRow) -> bool:
        """F-07: a non-service exception is counted; after max_retries in a row the request fails."""
        n = self._errors.get(req.id, 0) + 1
        self._errors[req.id] = n
        if n < self.s.max_retries:
            return False
        self._errors.pop(req.id, None)
        cur = await self.repo.get(req.id)
        if cur is None or not can_transition(cur.state_enum, S.FAILED):
            return True
        try:
            target = await self._transition(
                cur, S.FAILED, expect=cur.state_enum, error_code="internal_error",
                error_message=f"Internal error after {n} attempt(s); see the logs.",
            )
        except StaleState:
            return True
        await self._alert(f"{cur.public_id}: internal error after {n} attempt(s); the request was failed.", target)
        return True

    # -- helpers ------------------------------------------------------------------------------
    async def _transition(self, req: RequestRow, target: S, *, expect: S, detail: Any = None,
                          **fields: Any) -> RequestRow:
        new = await self.repo.transition(req.id, target, actor=ACTOR, expect=expect, detail=detail, **fields)
        await self.core.changed(new)
        return new

    async def _alert(self, text: str, req: RequestRow | None = None) -> None:
        if self.core.owner is None:
            log.warning("owner alert (no notifier): %s", text)
            return
        try:
            await self.core.owner.send_alert(text, request=req)
        except Exception:
            log.exception("owner alert failed")

    async def _emit(self, code: EventCode, severity: Severity, req: RequestRow | None, diagnostics: dict,
                    task: str, *, detail_key: str = "", error_code: str | None = None,
                    error_message: str | None = None) -> str | None:
        eid = await emit(self.repo, code=code, severity=severity, request=req, diagnostics=diagnostics, task=task,
                         cooldown_s=self.s.event_cooldown_s, detail_key=detail_key, error_code=error_code,
                         error_message=error_message)
        if eid:
            self.core.wake.dispatch.set()
        return eid

    def _arr(self, req: RequestRow) -> RadarrClient | SonarrClient:
        client = self.radarr if req.media_type == MediaType.MOVIE.value else self.sonarr
        name = "radarr" if req.media_type == MediaType.MOVIE.value else "sonarr"
        if client is None or not client.configured:
            raise ServiceError(name, "not_configured", f"{name} is not configured")
        return client

    def _policy(self, req: RequestRow) -> policy_mod.Policy:
        mt = MediaType(req.media_type)
        return policy_mod.Policy.from_settings(
            self.s, mt, year=req.year if mt is MediaType.MOVIE else None,
            season=req.season if mt is MediaType.TV else None,
            episode=req.episode if mt is MediaType.TV else None,
        )

    async def _releases(self, req: RequestRow) -> list[ReleaseCandidate]:
        """The *arr's own interactive search (read-only); used only in GRABBING."""
        if req.media_type == MediaType.MOVIE.value:
            return await self._arr(req).releases(req.arr_id)
        if req.episode is None:
            return await self._arr(req).releases(req.arr_id, req.season)
        # Single episode: Sonarr's episode id first, then the search for that episode only.
        sonarr = self._arr(req)
        episode_id = await sonarr.episode_id(req.arr_id, req.season, req.episode)
        if episode_id is None:  # the series was just added and its episode list is not ready yet: retry later
            raise ServiceError("sonarr", "episode_not_found", f"{episode_code(req.season, req.episode)} not listed yet")
        return await sonarr.releases_for_episode(episode_id)

    async def _find_grab(self, req: RequestRow, guid: str) -> str | None:
        if req.media_type == MediaType.MOVIE.value:
            return await self._arr(req).find_grab(req.arr_id, guid)
        return await self._arr(req).find_grab(req.arr_id, guid, season=req.season)

    async def _excluded_guids(self, request_id: int) -> set[str]:
        raw = await self.repo.kv_get(f"excluded:{request_id}")
        try:
            return set(json.loads(raw)) if raw else set()
        except ValueError:
            return set()

    async def _exclude(self, request_id: int, guids: set[str]) -> None:
        excluded = await self._excluded_guids(request_id) | guids
        await self.repo.kv_set(f"excluded:{request_id}", json.dumps(sorted(excluded)))

    async def _consume(self, token: str) -> None:
        await self.repo.mark_consumed(token)

    async def _grab_pending_since(self, request_id: int) -> float | None:
        """Timestamp of an unknown-outcome grab (kv `grab_pending:<id>`), or None."""
        raw = await self.repo.kv_get(f"grab_pending:{request_id}")
        try:
            return float(raw) if raw else None
        except ValueError:
            return None

    async def _mark_grab_pending(self, request_id: int) -> None:
        await self.repo.kv_set(f"grab_pending:{request_id}", str(time.time()))

    async def _clear_grab_pending(self, request_id: int) -> None:
        await self.repo.kv_set(f"grab_pending:{request_id}", "")

    async def _approved(self, req: RequestRow) -> dict | None:
        """The owner-approved release payload recorded by Core (kv `approved_release:<id>`)."""
        raw = await self.repo.kv_get(f"approved_release:{req.id}")
        if not raw:
            return None
        try:
            payload = json.loads(raw)
        except ValueError:
            return None
        return payload if isinstance(payload, dict) and isinstance(payload.get("release"), dict) else None

    async def _forget_guid(self, req: RequestRow) -> bool:
        """Drop the recorded release. Returns True when the grab outcome was unknown (F-04): that exact release is
        excluded from every later search so it can never be grabbed a second time."""
        uncertain = await self._grab_pending_since(req.id) is not None
        await self._clear_grab_pending(req.id)
        if uncertain and req.release_guid:
            await self._exclude(req.id, {req.release_guid})
            await self._alert(f"{req.public_id}: an earlier grab could not be confirmed; that release is excluded. "
                              "Check the download client for a stray copy.", req)
        await self.repo.update_fields(req.id, release_guid=None, release_title=None, release_indexer_id=None)
        return uncertain

    # -- RESOLVING ------------------------------------------------------------------------------
    async def _lookup(self, req: RequestRow) -> list[Identity]:
        arr = self._arr(req)
        if req.media_type == MediaType.MOVIE.value:
            if req.tmdb_id:
                d = await arr.lookup_tmdb(req.tmdb_id)
                return [identity_from_lookup(d)] if d else []
            return [identity_from_lookup(d) for d in await arr.lookup(req.title)]
        if req.tvdb_id:
            d = await arr.lookup_tvdb(req.tvdb_id)
            return [identity_from_lookup(d)] if d else []
        return [identity_from_lookup(d) for d in await arr.lookup(req.title)]

    def _match(self, req: RequestRow, idents: list[Identity]) -> tuple[Identity | None, list[Identity]]:
        if (req.tmdb_id or req.tvdb_id) and len(idents) == 1:
            return idents[0], []
        return match_identity(MediaType(req.media_type), req.title, req.year, idents)

    async def _already_available(self, req: RequestRow, ident: Identity) -> bool:
        jf = self.jellyfin
        if jf is None or not jf.configured:
            return False
        try:
            if req.media_type == MediaType.MOVIE.value:
                return await jf.find_movie(ident.tmdb_id, ident.title, ident.year) is not None
            if req.episode is not None:
                item = await jf.find_series(title=ident.title, tvdb_id=ident.tvdb_id, tmdb_id=ident.tmdb_id)
                return bool(item) and await jf.episode_present(str(item["Id"]), req.season, req.episode)
            sonarr = self._arr(req)
            series = await sonarr.get_by_tvdb(ident.tvdb_id) if ident.tvdb_id else None
            if not series:
                return False  # expected episode count unknown -> cannot claim completeness
            expected = await sonarr.expected_episode_count(series["id"], req.season)
            if expected <= 0:
                return False
            item = await jf.find_series(title=ident.title, tvdb_id=ident.tvdb_id, tmdb_id=ident.tmdb_id)
            return bool(item) and await jf.episode_count(item["Id"], req.season) >= expected
        except ServiceError as e:
            log.info("library check skipped for %s: %s", req.public_id, e)
            return False

    async def _resolve(self, req: RequestRow) -> None:
        idents = await self._lookup(req)
        confident, plausible = self._match(req, idents)
        if confident:
            if await self._already_available(req, confident):
                await self._transition(
                    req, S.FAILED, expect=S.RESOLVING, error_code="already_available",
                    error_message="This title is already available in the library.",
                    tmdb_id=confident.tmdb_id, tvdb_id=confident.tvdb_id, canonical_title=confident.title,
                )
                return
            new = await self._transition(
                req, S.SEARCHING, expect=S.RESOLVING, tmdb_id=confident.tmdb_id, tvdb_id=confident.tvdb_id,
                imdb_id=confident.imdb_id, canonical_title=confident.title, year=req.year or confident.year, retries=0,
            )
            await self._search(new)
            return
        if plausible:
            new = await self._transition(req, S.AWAITING_IDENTITY, expect=S.RESOLVING, retries=0)
            n = len(plausible)
            await self._propose_many(new, ApprovalKind.IDENTITY, [
                {"identity": p.as_payload(), "option": i + 1, "options": n} for i, p in enumerate(plausible)
            ])
            await self._emit(
                EventCode.MEDIA_AMBIGUOUS, Severity.INFO, new,
                {"query": {"title": req.title, "year": req.year, "season": req.season},
                 "candidates": [p.as_payload() for p in plausible]},
                "Help the owner pick the intended title among the candidates.",
            )
            return
        await self._transition(req, S.FAILED, expect=S.RESOLVING, error_code="not_found",
                               error_message="No matching title was found.")
        await self._alert(f"{req.public_id}: no match found for '{redact(req.title, limit=120)}'"
                          f"{f' ({req.year})' if req.year else ''}.", req)

    async def _propose_many(self, req: RequestRow, kind: ApprovalKind, bodies: list[dict]) -> list[str]:
        """One approval per option. Old pending options of this kind are superseded once up front; the new siblings
        are created with supersede=False so they stay clickable together."""
        await self.repo.supersede_pending(req.id, kind)
        return [await self.core.propose(req, kind, b, proposed_by="system", supersede=False) for b in bodies]

    # -- SEARCHING (read-only) ------------------------------------------------------------------
    async def _ensure_identity(self, req: RequestRow) -> RequestRow | None:
        if (req.media_type == MediaType.MOVIE.value and req.tmdb_id) or (
                req.media_type == MediaType.TV.value and req.tvdb_id):
            return req
        confident, plausible = self._match(req, await self._lookup(req))
        if confident is None:
            code = "ambiguous" if plausible else "not_found"
            await self._transition(req, S.FAILED, expect=S.SEARCHING, error_code=code,
                                   error_message="The title could not be identified unambiguously.")
            await self._alert(f"{req.public_id}: identity {code} during search; request failed.", req)
            return None
        await self.repo.update_fields(req.id, tmdb_id=confident.tmdb_id, tvdb_id=confident.tvdb_id,
                                      imdb_id=confident.imdb_id, canonical_title=confident.title,
                                      year=req.year or confident.year)
        return await self.repo.get(req.id)

    async def _prowlarr_search(self, req: RequestRow) -> SearchResult:
        """Prowlarr search, restricted to indexers the target *arr uses, then the hard identity check."""
        if self.prowlarr is None or not self.prowlarr.configured:
            raise ServiceError("prowlarr", "not_configured", "prowlarr is not configured")
        arr = self._arr(req)
        title = req.canonical_title or req.title
        if req.media_type == MediaType.MOVIE.value:
            query, category = f"{title} {req.year}", MOVIE_CATEGORY
        elif req.episode is not None:
            query, category = f"{title} {episode_code(req.season, req.episode)}", TV_CATEGORY
        else:
            query, category = f"{title} S{int(req.season):02d}", TV_CATEGORY
        overview = await self._indexer_overview(arr)
        allowed = {n.lower() for n in overview["working"]}
        if not allowed and self.core.indexers is not None:
            # Every indexer is disabled (failures): one self-heal (Test All, cooldown-limited) before giving up.
            check = await self.core.indexers.ensure(req.media_type, label=req.public_id)
            if check.healed:
                await self._alert(healed_alert_text(check, req.public_id), req)
            if check.ok:
                overview = await self._indexer_overview(arr)
                allowed = {n.lower() for n in overview["working"]}
        if not allowed:
            # Still no usable indexer: any card we sent could never be grabbed. Retry with backoff; the owner is
            # alerted via the service-error path.
            raise ServiceError(arr.service, "indexers_unavailable",
                               f"all {arr.service} indexers are disabled after failures; in {arr.service.title()} "
                               "open Settings > Indexers and press Test All")
        raw_results = await self.prowlarr.search(query, category)
        cands: list[ReleaseCandidate] = []
        raw_by_guid: dict[str, dict] = {}
        ignored_indexer = ignored_identity = 0
        used: dict[str, int] = {}
        unused: dict[str, int] = {}
        for raw in raw_results:
            shown = str(raw.get("indexer") or "?").strip()
            name = shown.lower()
            if not raw.get("guid") or name not in allowed:
                ignored_indexer += 1
                unused[shown] = unused.get(shown, 0) + 1
                continue
            used[shown] = used.get(shown, 0) + 1
            rc = normalize_prowlarr(raw)
            if not identity_ok(req, raw, rc):
                ignored_identity += 1
                continue
            cands.append(rc)
            raw_by_guid[rc.guid] = raw
        indexers = {"arr": arr.service.title(), "working": overview["working"], "down": overview["down"],
                    "results": used, "unused": unused}
        return SearchResult(candidates=cands, raw=raw_by_guid, results=len(raw_results),
                            ignored_indexer=ignored_indexer, ignored_identity=ignored_identity, indexers=indexers)

    @staticmethod
    async def _indexer_overview(arr: Any) -> dict[str, list[str]]:
        if hasattr(arr, "indexer_overview"):
            return await arr.indexer_overview()
        return {"working": sorted(await arr.working_indexer_names()), "down": []}  # test doubles

    async def _search(self, req: RequestRow) -> None:
        await self.repo.supersede_pending(req.id, ApprovalKind.IDENTITY)
        ident = await self._ensure_identity(req)
        if ident is None:
            return
        await self._propose_from_search(ident, expect=S.SEARCHING)

    async def _propose_from_search(self, req: RequestRow, *, expect: S) -> None:
        """Search, rank, and move to AWAITING_APPROVAL (one REQUEST card) or AWAITING_EXCEPTION (near misses)."""
        p = self._policy(req)
        found = await self._prowlarr_search(req)
        excluded = await self._excluded_guids(req.id)
        cands = [c for c in found.candidates if c.guid not in excluded]
        result = policy_mod.rank(cands, p)
        if result.selected is not None:
            await self._propose_selected(req, result, found, p, expect=expect)
        else:
            await self._no_qualifying(req, cands, result, found, p, expect=expect)

    async def _propose_selected(self, req: RequestRow, result: policy_mod.SelectionResult, found: SearchResult,
                                p: policy_mod.Policy, *, expect: S) -> None:
        chosen = result.selected
        assert chosen is not None
        c = chosen.candidate
        new = await self._transition(req, S.AWAITING_APPROVAL, expect=expect, retries=0)
        await supersede_proposals(self.repo, new.id)
        body = self._release_body(new, chosen, found.raw.get(c.guid, {}), p, found.summary(),
                                  fallback=result.fallback_used)
        if new.media_type == MediaType.TV.value and new.episode is None:  # R7: whole season, may replace episodes
            info = await self._season_card_info(new)
            if info:
                body["existing_episodes"] = info
            await self.repo.kv_set(f"existing_episodes:{new.id}", json.dumps(info["present"]) if info else "")
        # "Find another" is a sibling approval shown on the same card (its button approves ALTERNATIVE).
        await self.core.create_approval_quietly(
            new, ApprovalKind.ALTERNATIVE, {"action": "alternative", "guid": c.guid, "title": c.title},
            proposed_by="system", supersede=False)
        await self.core.propose(new, ApprovalKind.REQUEST, body, proposed_by="system", supersede=False)
        if found.ignored_indexer:
            log.info("%s: %d search result(s) from indexers the *arr does not use were ignored",
                     new.public_id, found.ignored_indexer)

    async def _season_card_info(self, req: RequestRow) -> dict | None:
        """R7 card line: the episodes of a whole-season request that Jellyfin already has. None when there are none
        or Jellyfin cannot be asked (the card then has no line). Never raises on a service error."""
        jf = self.jellyfin
        if jf is None or not jf.configured:
            return None
        try:
            item = await jf.find_series(title=req.canonical_title or req.title, tvdb_id=req.tvdb_id,
                                        tmdb_id=req.tmdb_id)
            if not item:
                return None
            present = await jf.season_episode_numbers(str(item["Id"]), int(req.season))
        except ServiceError as e:
            log.info("R7 card: Jellyfin check skipped for %s: %s", req.public_id, e.code)
            return None
        if not present:
            return None
        return {"season": int(req.season), "present": present, "expected": await self._expected_season_count(req)}

    async def _expected_season_count(self, req: RequestRow) -> int | None:
        """Sonarr's aired-episode count of the season, or None when unknown (the card then omits the total)."""
        try:
            series_id = req.arr_id
            if not series_id and req.tvdb_id:
                series = await self._arr(req).get_by_tvdb(int(req.tvdb_id))
                series_id = series["id"] if series else None
            if not series_id:
                return None
            return await self._arr(req).expected_episode_count(int(series_id), int(req.season)) or None
        except ServiceError as e:
            log.info("R7 card: expected episode count unavailable for %s: %s", req.public_id, e.code)
            return None

    @staticmethod
    def _release_body(req: RequestRow, rc: RankedCandidate, raw: dict, p: policy_mod.Policy, search: dict,
                      *, fallback: bool) -> dict:
        """The hash-bound payload of a REQUEST/EXCEPTION approval: the exact release and its policy result."""
        c = rc.candidate
        peers = (c.seeders or 0) + (c.leechers or 0) if (c.seeders is not None or c.leechers is not None) else None
        body: dict[str, Any] = {
            "requester": req.requester_name, "source": req.source, "media_type": req.media_type,
            "title": req.title, "year": req.year, "season": req.season, "episode": req.episode,
            "release": {
                "guid": c.guid, "indexer": c.indexer, "prowlarr_indexer_id": c.indexer_id, "title": c.title,
                "size_bytes": c.size_bytes, "seeders": c.seeders, "leechers": c.leechers, "peers": peers,
                "resolution": c.resolution, "codec": c.codec.value, "source": c.source,
                "languages": list(c.languages), "publish_date": c.publish_date, "info_url": c.info_url,
                "age_hours": raw.get("ageHours"),
            },
            "policy_checks": policy_checks(c, p),
            "search": search,
            "resolution_fallback": fallback,
        }
        if rc.violations:
            body["violations"] = [{"rule": v.rule, "detail": v.detail} for v in rc.violations]
        return body

    async def _no_qualifying(self, req: RequestRow, cands: list[ReleaseCandidate],
                             result: policy_mod.SelectionResult, found: SearchResult, p: policy_mod.Policy, *,
                             expect: S) -> None:
        near = result.near_misses[:MAX_EXCEPTION_OPTIONS]  # soft violations only: hard-excluded never offered
        new = await self._transition(req, S.AWAITING_EXCEPTION, expect=expect, retries=0)
        await supersede_proposals(self.repo, new.id)
        for rc in near:
            raw = found.raw.get(rc.candidate.guid, {})
            body = self._release_body(new, rc, raw, p, found.summary(), fallback=False)
            body["violations"] = [{"rule": v.rule, "detail": v.detail} for v in rc.violations]
            await self.core.propose(new, ApprovalKind.EXCEPTION, body, proposed_by="system", supersede=False)
        summary: dict[str, int] = {}
        for rc in result.near_misses:
            for v in rc.violations:
                summary[v.rule] = summary.get(v.rule, 0) + 1
        excluded: dict[str, int] = {}
        for rc in result.excluded:
            for v in rc.violations:
                excluded[v.rule] = excluded.get(v.rule, 0) + 1
        if not cands:
            lines = indexer_summary_lines(found.indexers)
            await self._alert(
                f"{req.public_id}: no release found for '{redact(req.title, limit=120)}' "
                f"({found.results} result(s); {found.ignored_indexer} from indexers Radarr/Sonarr do not use, "
                f"{found.ignored_identity} for another title or year). Use /alt to search again, or /cancel."
                + ("\n" + "\n".join(lines) if lines else ""), new)
        await self._emit(
            EventCode.NO_QUALIFYING_RELEASE, Severity.WARNING, new,
            {
                "policy": p.describe(),
                "search": found.summary(),
                "candidates_total": len(cands),
                "near_miss_count": len(result.near_misses),
                "excluded_count": len(result.excluded),
                "excluded_rules": excluded,
                "violation_summary": summary,
                "near_misses": [
                    {"title": rc.candidate.title, "size_bytes": rc.candidate.size_bytes,
                     "seeders": rc.candidate.seeders, "resolution": rc.candidate.resolution,
                     "codec": rc.candidate.codec.value, "source": rc.candidate.source,
                     "violations": [f"{v.rule}: {v.detail}" for v in rc.violations]}
                    for rc in near
                ],
            },
            "Explain why no release met the policy and which near miss (if any) is the safest exception.",
        )

    # -- GRABBING (only after an owner approval) ----------------------------------------------------
    async def _grab_approved(self, req: RequestRow) -> None:
        approved = await self._approved(req)
        if approved is None:
            await self._transition(req, S.FAILED, expect=S.GRABBING, error_code="internal_error",
                                   error_message="The approved release was not recorded.")
            await self._alert(f"{req.public_id}: the approved release was not recorded; the request was failed.", req)
            return
        if req.release_guid:
            if await self._awaiting_grab_outcome(req, S.GRABBING):
                return
            if await self._adopt_existing_grab(req, S.GRABBING):
                return
            uncertain = await self._forget_guid(req)  # crash before the POST, or an unknown outcome past its window
            req = await self.repo.get(req.id) or req
            if uncertain:
                await self._repropose(req, "an earlier grab could not be confirmed")
                return
        if self.s.dry_run:
            note = await self._vpn_before_grab(req, enforce=False)
            await self._dry_run_grab(req, approved, note)
            return
        await self._vpn_before_grab(req, enforce=self.s.vpn_required)  # before any write or POST
        await self._still_in(req, S.GRABBING)  # F-02: an owner cancel that landed first stops the grab
        req = await self._ensure_in_arr(req)  # added unmonitored, never searched
        match, reason = await self._match_approved(req, approved)
        if match is None or reason:
            await self._repropose(req, reason or "the release is no longer listed")
            return
        await self._grab(req, match, expect=S.GRABBING)

    async def _match_approved(self, req: RequestRow, approved: dict) -> tuple[ReleaseCandidate | None, str | None]:
        """Find the approved release in the *arr's interactive search: guid first, else same normalized title and
        size within 1 %. Returns (match, reason it is unusable or None)."""
        rel = approved["release"]
        cands = await self._releases(req)
        match = next((c for c in cands if c.guid == rel.get("guid")), None)
        if match is None:
            want = norm_title(str(rel.get("title") or ""))
            size = int(rel.get("size_bytes") or 0)
            same = [c for c in cands if norm_title(c.title) == want and _size_close(c.size_bytes, size)]
            match = max(same, key=lambda c: c.seeders or 0, default=None)
        return match, self._material_change(rel, match, str(approved.get("kind") or ""), self._policy(req))

    @staticmethod
    def _material_change(rel: dict, match: ReleaseCandidate | None, kind: str, p: policy_mod.Policy) -> str | None:
        if match is None:
            return "the release is no longer listed in the media manager"
        if policy_mod.hard_exclusions(match, p):
            return "the release is now excluded by policy"
        if not _size_close(match.size_bytes, int(rel.get("size_bytes") or 0)):
            return "its size changed"
        old = rel.get("seeders")
        if old is not None and (match.seeders is None or match.seeders < old / 2):
            return "its seeders dropped"
        if kind == ApprovalKind.REQUEST.value and any(
                v.rule in ("size", "season_pack", "seeders") for v in policy_mod.soft_violations(match, p)):
            return "it no longer meets the policy"  # non-exception approvals keep the policy minimums
        return None

    async def _repropose(self, req: RequestRow, reason: str) -> None:
        """The approved release is missing or changed: never grab another. Search again and propose the result."""
        await self._alert(f"{req.public_id}: the approved torrent is no longer available ({reason}). "
                          "Searching again; any new option needs your approval.", req)
        await self.repo.kv_set(f"approved_release:{req.id}", "")
        await self.repo.update_fields(req.id, release_guid=None, release_title=None, release_indexer_id=None)
        await self._propose_from_search(req, expect=S.GRABBING)

    async def _dry_run_grab(self, req: RequestRow, approved: dict, note: str) -> None:
        """F-10: dry-run never adds to the *arr. A title already in the library gets a read-only match check."""
        rel = approved["release"]
        suffix = f"; {note}" if note else ""
        arr_id = req.arr_id or await self._existing_arr_id(req)
        if not arr_id:
            await self._alert(f"DRY RUN: would add {redact(req.canonical_title or req.title, limit=120)} "
                              f"(unmonitored) and grab {redact(str(rel.get('title')), limit=200)}{suffix}", req)
            await self._transition(req, S.FAILED, expect=S.GRABBING, error_code="dry_run",
                                   error_message="Dry run: the approved release would be grabbed; nothing was changed.",
                                   detail={"dry_run": True})
            return
        view = RequestRow({**req.data, "arr_id": arr_id})  # read-only view: the arr id is not persisted in dry-run
        match, reason = await self._match_approved(view, approved)
        if match is None or reason:
            await self._repropose(req, reason or "the release is no longer listed")
            return
        await self._alert(f"DRY RUN: would grab {redact(match.title, limit=200)} ({human_size(match.size_bytes)}, "
                          f"{match.seeders if match.seeders is not None else 'unknown'} seeders{suffix})", req)
        await self._transition(req, S.FAILED, expect=S.GRABBING, error_code="dry_run",
                               error_message="Dry run: the approved release was not downloaded.",
                               release_title=match.title, detail={"dry_run": True})

    async def _existing_arr_id(self, req: RequestRow) -> int | None:
        """Read-only: the *arr id of the title if it is already in the library (dry-run never adds)."""
        arr = self._arr(req)
        if req.media_type == MediaType.MOVIE.value:
            if not req.tmdb_id:
                return None
            item = await arr.get_by_tmdb(int(req.tmdb_id))
        else:
            if not req.tvdb_id:
                return None
            item = await arr.get_by_tvdb(int(req.tvdb_id))
        return int(item["id"]) if item else None

    async def _ensure_in_arr(self, req: RequestRow) -> RequestRow:
        if req.arr_id:
            return req
        arr = self._arr(req)
        if req.media_type == MediaType.MOVIE.value:
            item = await arr.add_movie(req.tmdb_id)
        else:
            item = await arr.add_series(req.tvdb_id)
        await self.repo.update_fields(req.id, arr_id=int(item["id"]), imdb_id=req.imdb_id or item.get("imdbId"),
                                      canonical_title=req.canonical_title or item.get("title"))
        new = await self.repo.get(req.id)
        assert new
        if item.get("monitored") is True:
            # F-16: a pre-existing, monitored item is reused unchanged; its own RSS may grab outside policy.
            arr_name = "Radarr" if req.media_type == MediaType.MOVIE.value else "Sonarr"
            await self._alert(
                f"{req.public_id}: {redact(new.canonical_title or new.title, limit=120)} is already monitored in "
                f"{arr_name} — its own RSS may grab outside Jellykeeperr's policy.", new)
        return new

    async def _awaiting_grab_outcome(self, req: RequestRow, expect: S) -> bool:
        """F-04: True while an unknown grab outcome is inside its window. Only history is polled here;
        the release is never POSTed again. Returns False once the window has passed."""
        since = await self._grab_pending_since(req.id)
        if since is None or time.time() - since >= GRAB_WINDOW_S:
            return False
        try:
            dl = await self._find_grab(req, req.release_guid)
        except ServiceError as e:
            log.info("%s: history unavailable while the grab outcome is unknown (%s)", req.public_id, e.code)
            return True
        if dl:
            await self._to_queued(req, expect, dl, None)
        return True

    async def _adopt_existing_grab(self, req: RequestRow, expect: S) -> bool:
        """Restart/at-most-once rule: if `release_guid` was already grabbed, adopt its downloadId."""
        if not (req.release_guid and req.arr_id):
            return False
        dl = await self._find_grab(req, req.release_guid)
        if not dl:
            return False
        await self._to_queued(req, expect, dl, None)
        return True

    async def _vpn_before_grab(self, req: RequestRow, *, enforce: bool) -> str:
        """Fresh VPN check right before a grab. Returns a short note for the dry-run alert ("" when the check is
        not configured). When `enforce` and the check fails: one owner alert per cooldown, then ServiceError."""
        vpn = self.vpn
        if vpn is None or not vpn.configured:
            return ""
        st = await vpn.check(label=req.public_id)
        if st.ok:
            return f"VPN ok, exit {mask_ip(st.vpn_ip)}"
        reason = "; ".join(st.reasons) or "VPN check failed"
        if not enforce:
            return f"VPN check FAILED: {reason}"
        eid = await self._emit(
            EventCode.SERVICE_UNREACHABLE, Severity.ERROR, req, {"service": "vpn", "reason": reason},
            "Explain why the VPN check blocked the download and what the owner should check.",
            detail_key="vpn", error_code="vpn_down", error_message=reason,
        )
        if eid:  # deduplicated within the cooldown -> no repeated alert for the same outage
            await self._alert(f"{req.public_id}: download blocked, VPN check failed ({reason}).", req)
        raise ServiceError("vpn", "vpn_down", reason)

    async def _grab(self, req: RequestRow, cand: ReleaseCandidate, *, expect: S) -> None:
        """POST exactly `cand` (the *arr's copy of the approved release) and move to QUEUED."""
        arr = self._arr(req)
        await self._still_in(req, expect)  # F-02: an owner cancel that landed before the POST stops the grab
        await self.repo.update_fields(req.id, release_guid=cand.guid, release_title=cand.title,
                                      release_indexer_id=cand.indexer_id)
        try:
            await arr.grab(cand.guid, cand.indexer_id)
        except ServiceError as e:
            if e.status is not None and 400 <= e.status < 500:
                # Definitive refusal (404 = expired from the *arr cache, 4xx = rejected): nothing was grabbed.
                # Never grab a different release on its own: the search runs again and the owner decides.
                reason = "the media manager no longer has it" if isinstance(e, ReleaseExpired) \
                    else f"the media manager refused it ({e.code})"
                await self._exclude(req.id, {cand.guid})
                await self.repo.update_fields(req.id, release_guid=None, release_title=None, release_indexer_id=None)
                await self._repropose(req, reason)
                return
            # F-04: outcome unknown (timeout, 5xx, unreadable answer). The guid is kept and the POST is never
            # repeated; the pipeline only polls history until GRAB_WINDOW_S has passed.
            await self._mark_grab_pending(req.id)
            log.warning("%s: grab outcome unknown (%s); polling history, not re-posting", req.public_id, e.code)
            return
        dl = await self._poll_grab(req, cand.guid)
        try:
            await self._to_queued(req, expect, dl, cand)
        except StaleState:
            cur = await self.repo.get(req.id)
            if cur is None or cur.state_enum is not S.CANCELLED:
                raise
            # F-02: the owner cancelled while the grab was in flight. The grab must not survive the cancel.
            await self._remove_cancelled_grab(cur, dl)

    async def _still_in(self, req: RequestRow, expect: S) -> None:
        cur = await self.repo.get(req.id)
        if cur is None or cur.state_enum is not expect:
            raise StaleState(cur.state_enum if cur else expect, expect)

    async def _remove_cancelled_grab(self, req: RequestRow, download_id: str | None) -> None:
        """Remove a grab that the owner cancelled mid-flight (blocklist=false). Without a download id yet, the
        monitor's cancelled-removal pass resolves it through history and removes it."""
        if self.s.dry_run:
            log.info("dry run: would remove the cancelled grab of %s", req.public_id)
            return
        if not download_id:
            log.info("%s: cancelled grab not visible in history yet; the monitor will resolve and remove it",
                     req.public_id)
            return
        await self.repo.update_fields(req.id, download_id=download_id)  # the monitor removes it if this fails
        try:
            await self._arr(req).remove_queue_item(download_id, blocklist=False, arr_id=req.arr_id)
        except ServiceError as e:
            log.info("cancelled grab of %s not removed yet: %s", req.public_id, e.code)
            return
        await self.repo.kv_set(f"removed:{req.id}", "1")

    async def _poll_grab(self, req: RequestRow, guid: str) -> str | None:
        for delay in self.grab_poll_delays:
            await asyncio.sleep(delay)
            try:
                dl = await self._find_grab(req, guid)
            except ServiceError as e:
                log.info("history lookup failed for %s: %s", req.public_id, e)
                continue
            if dl:
                return dl
        log.warning("%s: grab not yet visible in history; monitor will correlate later", req.public_id)
        return None

    async def _to_queued(self, req: RequestRow, expect: S, download_id: str | None,
                         cand: ReleaseCandidate | None) -> None:
        fields: dict[str, Any] = {"retries": 0, "error_code": None, "error_message": None, "progress": 0.0,
                                  "eta_seconds": None, "last_progress_at": time.time()}
        if cand is not None:
            fields.update(release_guid=cand.guid, release_title=cand.title, release_indexer_id=cand.indexer_id)
        if download_id:
            fields["download_id"] = download_id
        await self._transition(req, S.QUEUED, expect=expect,
                               detail={"release": redact(cand.title, limit=200) if cand else req.release_title,
                                       "download_id": download_id}, **fields)
        await self._clear_grab_pending(req.id)
        await supersede_proposals(self.repo, req.id)

    # -- approvals --------------------------------------------------------------------------------
    async def _approved_unconsumed(self) -> list[dict]:
        """Approved RETRY/ALTERNATIVE approvals not yet acted on. (REQUEST/EXCEPTION approvals are applied by
        Core, which moves the request to GRABBING; the approved release is then read from kv.)"""
        return await self.repo.list_approved_unconsumed((ApprovalKind.RETRY, ApprovalKind.ALTERNATIVE))

    async def _process_approvals(self) -> None:
        for appr in await self._approved_unconsumed():
            req = await self.repo.get(appr["request_id"])
            if req is None:
                await self._consume(appr["token"])
                continue
            if self._not_before.get(req.id, 0) > time.time():
                continue  # F-19: the request is backing off after a service error; try again later
            kind = ApprovalKind(appr["kind"])
            handler = {ApprovalKind.RETRY: self._apply_retry, ApprovalKind.ALTERNATIVE: self._apply_alternative}[kind]
            try:
                await handler(req, appr)
            except StaleState:
                await self._consume(appr["token"])
            except ServiceError as e:
                if await self._service_error(req.id, e, can_fail=False):
                    await self._consume(appr["token"])
            except Exception:
                log.exception("approval %s failed", appr["kind"])
                n = self._approval_errors.get(appr["token"], 0) + 1
                self._approval_errors[appr["token"]] = n
                if n >= self.s.max_retries:
                    self._approval_errors.pop(appr["token"], None)
                    await self._consume(appr["token"])
                    await self._alert(f"{req.public_id}: the approved {kind.value} could not be carried out after "
                                      f"{n} attempts (internal error); check /status and retry if needed.", req)
            else:
                self._approval_errors.pop(appr["token"], None)

    async def _apply_retry(self, req: RequestRow, appr: dict) -> None:
        if req.state_enum is not S.FAILED:
            await self._consume(appr["token"])
            return
        await self._transition(req, S.SEARCHING, expect=S.FAILED, detail={"approval": "retry"}, retries=0,
                               error_code=None, error_message=None, release_guid=None, release_title=None,
                               release_indexer_id=None, download_id=None, progress=None, eta_seconds=None,
                               last_progress_at=None)
        await self._clear_grab_pending(req.id)
        await self._consume(appr["token"])
        self._not_before.pop(req.id, None)

    async def _pending_proposal_guids(self, request_id: int) -> set[str]:
        """Releases currently offered to the owner for this request (cards that are still pending)."""
        out: set[str] = set()
        proposal_kinds = {ApprovalKind.REQUEST.value, ApprovalKind.EXCEPTION.value, ApprovalKind.ALTERNATIVE.value}
        for a in await self.repo.pending_approvals():
            if a["request_id"] != request_id or a["kind"] not in proposal_kinds:
                continue
            payload = json.loads(a["payload"])
            guid = payload.get("guid") or (payload.get("release") or {}).get("guid")
            if guid:
                out.add(str(guid))
        return out

    async def _apply_alternative(self, req: RequestRow, appr: dict) -> None:
        """Find another: exclude the offered release(s), withdraw the cards, search again."""
        state = req.state_enum
        allowed = {S.AWAITING_APPROVAL, S.AWAITING_EXCEPTION, S.QUEUED, S.DOWNLOADING, S.STALLED, S.FAILED}
        if state not in allowed or not can_transition(state, S.SEARCHING):
            await self._consume(appr["token"])
            if state not in TERMINAL_STATES:
                await self._alert(f"{req.public_id}: cannot look for an alternative while {state.value}.", req)
            return
        payload = json.loads(appr["payload"])
        guids = await self._pending_proposal_guids(req.id)
        if payload.get("guid"):
            guids.add(str(payload["guid"]))
        download_id = None
        removed = False
        if state not in APPROVAL_STATES:
            download_id = req.download_id
            if not download_id and req.release_guid:
                # F-03: a grab exists but is not correlated yet. Resolve it first; never search beside it.
                download_id = await self._find_grab(req, req.release_guid)
                if not download_id:
                    await self._alert(f"{req.public_id}: the current download is not tracked yet; "
                                      "try again in a minute", req)
                    await self._consume(appr["token"])
                    return
            if download_id:
                # Never leave the old torrent running next to the new grab (double acquisition).
                if self.s.dry_run:
                    await self._alert(f"DRY RUN: would remove the current download of {req.public_id} "
                                      "(blocklisted) before searching for an alternative.", req)
                else:
                    removed = await self._arr(req).remove_queue_item(download_id, blocklist=True, arr_id=req.arr_id)
        if req.release_guid:
            guids.add(req.release_guid)
        await self._exclude(req.id, guids)
        await self._transition(req, S.SEARCHING, expect=state, retries=0,
                               detail={"approval": "alternative", "removed_from_queue": removed},
                               error_code=None, error_message=None, release_guid=None, release_title=None,
                               release_indexer_id=None, download_id=None, progress=None, eta_seconds=None,
                               last_progress_at=None)
        await self._clear_grab_pending(req.id)
        await supersede_proposals(self.repo, req.id)
        await self._consume(appr["token"])
        if download_id and not self.s.dry_run:
            note = ("removed from the queue and blocklisted" if removed
                    else "was no longer in the queue (nothing removed)")
            await self._alert(f"{req.public_id}: the current download {note}; searching for an alternative.", req)

    # -- service errors ------------------------------------------------------------------------------
    async def _service_error(self, request_id: int, err: ServiceError, *, can_fail: bool) -> bool:
        """Count a failure; on exhaustion emit SERVICE_UNREACHABLE and fail (if allowed). Returns exhausted."""
        cur = await self.repo.get(request_id)
        if cur is None or cur.state_enum in TERMINAL_STATES and cur.state_enum is not S.FAILED:
            return True
        retries = (cur.retries or 0) + 1
        exhausted = err.code == "not_configured" or retries >= self.s.max_retries
        log.warning("%s: %s error %s (attempt %d/%d)", cur.public_id, err.service, err.code, retries,
                    self.s.max_retries)
        if not exhausted:
            await self.repo.update_fields(cur.id, retries=retries)
            self._not_before[cur.id] = time.time() + min(30.0 * 2 ** (retries - 1), 600.0)
            return False
        self._not_before.pop(cur.id, None)
        target = cur
        if can_fail and can_transition(cur.state_enum, S.FAILED):
            try:
                target = await self._transition(
                    cur, S.FAILED, expect=cur.state_enum, retries=retries, error_code=("indexers_unavailable" if err.code == "indexers_unavailable" else "service_unreachable"),
                    error_message=f"{err.service} is unavailable ({err.code}).",
                )
            except StaleState:
                return True
        else:
            await self.repo.update_fields(cur.id, retries=0)
        eid = await self._emit(
            EventCode.SERVICE_UNREACHABLE, Severity.ERROR, target,
            {"service": err.service, "code": err.code, "status": err.status, "attempts": retries,
             "stage": cur.state},
            "Diagnose why the media service is failing and whether waiting will help.",
            detail_key=err.service, error_code=err.code, error_message=err.message,
        )
        if eid:  # deduplicated within the cooldown -> no repeat alert
            await self._alert(f"{cur.public_id}: {err.service} failed ({err.code}) after {retries} attempt(s).", target)
        return True
