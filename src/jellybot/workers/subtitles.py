"""Subtitle worker: strict English SubRip for requests in CHECKING_SUBTITLES.

Per video file: an existing English sidecar on disk (or one Bazarr reports) is
accepted as-is; otherwise OpenSubtitles.com is searched, candidates are filtered
before any download, at most two downloads are attempted, and only a payload
that validates as UTF-8 SubRip is written as `<video stem>.en.srt` (never
overwriting anything). Nothing is ever converted.

Whatever happens, the request always ends in AVAILABLE: missing subtitles never
fail playable media. Missing/partial results raise SUBTITLE_NOT_FOUND and a
private owner alert. Work per tick is bounded; long seasons continue on the next
tick with progress persisted in kv `subs:<request_id>`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from ..db import RequestRow, StaleState
from ..dispatcher.events import emit
from ..models import EventCode, MediaType, RequestSource, Severity, episode_code
from ..models import RequestState as S
from ..sanitize import redact
from ..services.base import ServiceError
from ..services.opensubtitles import filter_candidates
from ..subtitles import paths as P
from ..subtitles.srt import validate_srt

if TYPE_CHECKING:
    from ..core import Core
    from ..services.opensubtitles import DownloadInfo, SubtitleCandidate

log = logging.getLogger(__name__)

ACTOR = "worker:subtitles"
_IMDB_OK = re.compile(r"(?i)(tt)?\d+$")
KV_PAUSE = "subs:opensubtitles:paused_until"
MAX_ATTEMPTS_PER_VIDEO = 2
MAX_DEFERRALS = 20  # ticks without progress (service down / rate limited) before giving up
MAX_ERRORS = 3  # unexpected exceptions for one request before giving up

# per-video statuses
PENDING, EXISTING, WRITTEN, MISSING, SKIPPED, WOULD_WRITE = (
    "pending", "existing", "written", "missing", "skipped", "would_write")


# --- ports (implemented by the media engineer's clients; Protocols avoid import coupling) ----

class EpisodeFileLike(Protocol):
    @property
    def episode_id(self) -> int: ...
    @property
    def season(self) -> int: ...
    @property
    def episode(self) -> int: ...
    @property
    def path(self) -> str: ...


class RadarrFiles(Protocol):
    async def get_movie_files(self, movie_id: int) -> list[str]: ...


class SonarrFiles(Protocol):
    async def get_episode_files(self, series_id: int, season: int) -> list[EpisodeFileLike]: ...


class SubtitleProvider(Protocol):
    remaining: int | None
    reset_at: float | None

    async def search_movie(self, *, tmdb_id: int | None = None, imdb_id: str | int | None = None,
                           moviehash: str | None = None) -> list[SubtitleCandidate]: ...
    async def search_episode(self, *, season: int, episode: int, parent_tmdb_id: int | None = None,
                             parent_imdb_id: str | int | None = None,
                             moviehash: str | None = None) -> list[SubtitleCandidate]: ...
    async def download(self, file_id: int) -> DownloadInfo: ...
    async def fetch(self, link: str, *, max_bytes: int) -> bytes: ...


class BazarrStatus(Protocol):
    @property
    def enabled(self) -> bool: ...
    async def has_english_srt_movie(self, radarr_id: int) -> bool: ...
    async def episodes_english_srt(self, series_id: int) -> set[int]: ...
    async def scan_disk_movie(self, radarr_id: int) -> bool: ...
    async def scan_disk_series(self, series_id: int) -> bool: ...


JellyfinRefresh = Callable[[str], Awaitable[Any]]  # called with the *arr path of a video that got a new SRT


@dataclass(slots=True)
class _Budget:
    downloads: int
    searches: int
    stop: bool = False  # provider rate-limited: no more provider calls this tick


class SubtitleWorker:
    def __init__(self, core: Core, radarr: RadarrFiles, sonarr: SonarrFiles, opensubs: SubtitleProvider | None,
                 bazarr: BazarrStatus | None = None, jellyfin_refresh: JellyfinRefresh | None = None, *,
                 max_downloads_per_tick: int = 10, max_searches_per_tick: int = 30,
                 clock: Callable[[], float] = time.time):
        self.core = core
        self.s = core.s
        self.repo = core.repo
        self.radarr = radarr
        self.sonarr = sonarr
        self.opensubs = opensubs
        self.bazarr = bazarr
        self.jellyfin_refresh = jellyfin_refresh
        self.max_downloads_per_tick = max(1, max_downloads_per_tick)
        self.max_searches_per_tick = max(1, max_searches_per_tick)
        self.clock = clock

    # --- loop -------------------------------------------------------------------
    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.tick()
            except Exception:
                log.exception("subtitle tick failed")
            try:
                await asyncio.wait_for(stop.wait(), timeout=max(5, self.s.monitor_interval_s))
            except TimeoutError:
                pass

    async def tick(self) -> int:
        """Process requests in CHECKING_SUBTITLES. Returns how many reached AVAILABLE."""
        budget = _Budget(self.max_downloads_per_tick, self.max_searches_per_tick)
        done = 0
        for req in await self.repo.list_by_state([S.CHECKING_SUBTITLES.value]):
            try:
                done += await self._process(req, budget)
            except Exception as e:
                log.exception("subtitles for %s failed", req.public_id)
                done += await self._on_error(req, e)
        return done

    # --- progress ---------------------------------------------------------------
    def _key(self, req: RequestRow) -> str:
        return f"subs:{req.id}"

    async def _load(self, req: RequestRow) -> dict:
        raw = await self.repo.kv_get(self._key(req))
        try:
            prog = json.loads(raw) if raw else {}
        except ValueError:
            prog = {}
        if not isinstance(prog, dict) or prog.get("done"):
            prog = {}
        prog.setdefault("deferrals", 0)
        prog.setdefault("errors", 0)
        prog.setdefault("matches", 0)
        prog.setdefault("downloads", 0)
        prog.setdefault("provider_status", "not_used")
        return prog

    async def _save(self, req: RequestRow, prog: dict) -> None:
        await self.repo.kv_set(self._key(req), json.dumps(prog, separators=(",", ":")))

    async def _on_error(self, req: RequestRow, e: Exception) -> int:
        try:
            prog = await self._load(req)
            prog["errors"] += 1
            if prog["errors"] >= MAX_ERRORS:
                return await self._finalize(req, prog, skip_reason=f"internal_error:{type(e).__name__}")
            await self._save(req, prog)
        except Exception:
            log.exception("could not record subtitle error for %s", req.public_id)
        return 0

    # --- per request --------------------------------------------------------------
    async def _process(self, req: RequestRow, budget: _Budget) -> int:
        prog = await self._load(req)
        if "videos" not in prog:
            try:
                prog["videos"] = await self._resolve_videos(req)
            except (ServiceError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
                prog["deferrals"] += 1
                log.info("video files for %s unavailable: %s", req.public_id, e)
                if prog["deferrals"] >= MAX_DEFERRALS:
                    return await self._finalize(req, prog, skip_reason="video_files_unavailable")
                await self._save(req, prog)
                return 0
            if not prog["videos"]:
                return await self._finalize(req, prog, skip_reason="no_video_files")

        if not P.media_root_available(self.s.media_root):
            return await self._finalize(req, prog, skip_reason="media_root_unavailable")

        videos: dict[str, dict] = prog["videos"]
        if not prog.get("bazarr_checked"):
            await self._apply_bazarr(req, videos)
            prog["bazarr_checked"] = True

        progressed = False
        for v in videos.values():
            if v["status"] != PENDING:
                continue
            before = v["status"]
            await self._process_video(req, v, prog, budget)
            progressed = progressed or v["status"] != before
            await self._save(req, prog)
            if budget.stop or budget.downloads <= 0 or budget.searches <= 0:
                break

        pending = [v for v in videos.values() if v["status"] == PENDING]
        if pending and not progressed and budget.stop:  # provider trouble, not just this tick's budget
            prog["deferrals"] += 1
            if prog["deferrals"] >= MAX_DEFERRALS:
                for v in pending:
                    v.update(status=MISSING, reason=v.get("reason") or f"provider_{prog['provider_status']}")
                pending = []
        if pending:
            await self._save(req, prog)
            return 0
        return await self._finalize(req, prog)

    async def _resolve_videos(self, req: RequestRow) -> dict[str, dict]:
        if not req.arr_id:
            raise ValueError("request has no arr_id")
        videos: dict[str, dict] = {}
        if req.media_type == MediaType.MOVIE.value:
            for i, path in enumerate(await self.radarr.get_movie_files(int(req.arr_id))):
                if isinstance(path, str) and path and path not in videos:
                    videos[path] = {"label": "movie" if i == 0 else f"movie#{i + 1}", "path": path,
                                    "status": PENDING, "attempts": 0, "tried": []}
            return videos
        files = await self.sonarr.get_episode_files(int(req.arr_id), int(req.season))
        for f in files:
            if f.season != req.season or not f.path:
                continue
            if req.episode is not None and int(f.episode) != int(req.episode):
                continue  # single-episode request: only that episode's file
            label = f"S{int(f.season):02d}E{int(f.episode):02d}"
            if f.path in videos:  # multi-episode file: one path, several episodes
                videos[f.path]["label"] += f"+E{int(f.episode):02d}"
                videos[f.path]["multi"] = True
                continue
            videos[f.path] = {"label": label, "path": f.path, "status": PENDING, "attempts": 0, "tried": [],
                              "episode_id": int(f.episode_id), "season": int(f.season), "episode": int(f.episode)}
        return dict(sorted(videos.items(), key=lambda kv: kv[1]["label"]))

    async def _apply_bazarr(self, req: RequestRow, videos: dict[str, dict]) -> None:
        if self.bazarr is None or not getattr(self.bazarr, "enabled", True):
            return
        try:
            if req.media_type == MediaType.MOVIE.value:
                if await self.bazarr.has_english_srt_movie(int(req.arr_id)):
                    for v in videos.values():
                        v.update(status=EXISTING, reason="bazarr")
            else:
                have = await self.bazarr.episodes_english_srt(int(req.arr_id))
                for v in videos.values():
                    if v.get("episode_id") in have and not v.get("multi"):
                        v.update(status=EXISTING, reason="bazarr")
        except Exception as e:  # noqa: BLE001 - status only; never blocks the disk check
            log.info("bazarr status unavailable for %s: %s", req.public_id, e)

    # --- per video ----------------------------------------------------------------
    async def _process_video(self, req: RequestRow, v: dict, prog: dict, budget: _Budget) -> None:
        try:
            target = P.plan_target(v["path"], media_root=self.s.media_root, path_map=self.s.media_path_map)
        except P.PathRefused as e:
            if e.code == P.EXISTS:
                v.update(status=EXISTING, reason="on_disk")
            else:
                v.update(status=MISSING, reason=f"path:{e.code}")
            return

        if self.s.dry_run:
            v.update(status=WOULD_WRITE, reason="dry_run")
            return
        provider = self.opensubs
        if self.s.subtitle_provider != "opensubtitles":
            v.update(status=SKIPPED, reason="provider_disabled")
            return
        if provider is None or not getattr(provider, "configured", True):
            v.update(status=SKIPPED, reason="provider_unconfigured")
            prog["provider_status"] = "unconfigured"
            return
        if await self._paused():
            v.update(status=MISSING, reason="provider_quota")
            prog["provider_status"] = "quota_paused"
            return
        if v.get("multi"):
            v.update(status=MISSING, reason="multi_episode_file")
            return
        if budget.stop or budget.searches <= 0 or budget.downloads <= 0:
            return

        tmdb = int(req.tmdb_id) if req.tmdb_id else None
        imdb = req.imdb_id if _IMDB_OK.match(str(req.imdb_id or "")) else None
        if not (tmdb or imdb):  # tmdb first, then imdb (tt-prefix tolerated); TVDB has no subtitle search
            v.update(status=MISSING, reason="no_ids")
            return
        if "moviehash" not in v:  # once per video; silently None when unreadable or < 64 KiB
            v["moviehash"] = await asyncio.to_thread(P.osdb_hash, target.video_path)

        budget.searches -= 1
        try:
            if req.media_type == MediaType.MOVIE.value:
                raw = await provider.search_movie(tmdb_id=tmdb, imdb_id=imdb, moviehash=v["moviehash"])
                fr = filter_candidates(raw, release_title=req.release_title, tmdb_id=tmdb, imdb_id=imdb)
            else:
                raw = await provider.search_episode(season=v["season"], episode=v["episode"], parent_tmdb_id=tmdb,
                                                    parent_imdb_id=imdb, moviehash=v["moviehash"])
                fr = filter_candidates(raw, release_title=req.release_title, season=v["season"],
                                       episode=v["episode"], parent_tmdb_id=tmdb, parent_imdb_id=imdb)
        except ServiceError as e:
            self._provider_error(e, prog, budget)
            if not budget.stop:  # permanent for this request (bad response, 404...): do not loop forever
                v.update(status=MISSING, reason=f"search:{e.code}")
            return
        prog["provider_status"] = "ok"
        prog["matches"] += len(fr.candidates)
        cands = [c for c in fr.candidates if c.file_id not in v["tried"]]
        if not cands:
            if not v["tried"]:
                v.update(status=MISSING, reason="no_match")
            else:
                v.update(status=MISSING, reason=v.get("reason") or "no_match")
            return

        for c in cands:
            if v["attempts"] >= MAX_ATTEMPTS_PER_VIDEO:
                break
            if budget.downloads <= 0 or budget.stop:
                return  # stays pending; next tick continues
            if await self._paused():
                v.update(status=MISSING, reason="provider_quota")
                prog["provider_status"] = "quota_paused"
                return
            v["attempts"] += 1
            v["tried"].append(c.file_id)
            budget.downloads -= 1
            prog["downloads"] += 1
            result = await self._try_candidate(req, v, c, target, prog, budget)
            if result is not None:
                return
        if v["status"] == PENDING and not budget.stop:
            v.update(status=MISSING, reason=v.get("reason") or "no_valid_srt")

    async def _try_candidate(self, req: RequestRow, v: dict, c: Any, target: P.SubtitleTarget, prog: dict,
                             budget: _Budget) -> str | None:
        """Download, validate and write one candidate. Returns a final status, or None to try the next."""
        provider = self.opensubs
        assert provider is not None
        try:
            info = await provider.download(c.file_id)
        except ServiceError as e:
            if e.code == "rate_limited":  # no quota consumed: give the attempt back
                v["attempts"] -= 1
                v["tried"].remove(c.file_id)
                prog["downloads"] -= 1
            self._provider_error(e, prog, budget)
            if e.code == "quota_exhausted":
                await self._store_pause(provider)
                v.update(status=MISSING, reason="provider_quota")
                return MISSING
            if budget.stop:
                return PENDING
            v["reason"] = f"download:{e.code}"
            return None
        await self._store_pause(provider)
        # Extension check on the name the provider reports (falling back to the search result's name).
        # Anything that is not `.srt` (or has no name at all) is refused before the link is fetched.
        name = info.file_name or c.file_name or ""
        if not name.lower().endswith(".srt"):
            v["reason"] = "not_srt"
            return None
        try:
            data = await provider.fetch(info.link, max_bytes=self.s.subtitle_max_bytes)
        except ServiceError as e:
            v["reason"] = f"fetch:{e.code}"
            if e.code == "rate_limited":
                self._provider_error(e, prog, budget)
                return PENDING
            return None
        check = validate_srt(data, max_bytes=self.s.subtitle_max_bytes, expect_english=True)
        if not check.ok:
            v["reason"] = f"invalid:{check.reason}"
            log.info("%s %s: rejected subtitle file %s (%s)", req.public_id, v["label"], c.file_id, check.reason)
            return None
        try:
            await asyncio.to_thread(P.write_srt_atomic, target, data, media_root=self.s.media_root)
        except P.PathRefused as e:
            if e.code == P.EXISTS:
                v.update(status=EXISTING, reason="appeared")
                return EXISTING
            v.update(status=MISSING, reason=f"write:{e.code}")
            return MISSING
        v.update(status=WRITTEN, reason="opensubtitles", cues=check.cue_count)
        await self.repo.audit(ACTOR, "subtitle.write", req.id, {"label": v["label"], "file_id": c.file_id,
                                                                "cues": check.cue_count})
        if self.jellyfin_refresh is not None:
            try:
                await self.jellyfin_refresh(v["path"])
            except Exception as e:  # noqa: BLE001 - best effort
                log.info("jellyfin refresh failed for %s: %s", req.public_id, e)
        return WRITTEN

    def _provider_error(self, e: ServiceError, prog: dict, budget: _Budget) -> None:
        prog["provider_status"] = e.code
        if e.code in ("rate_limited", "quota_exhausted", "unreachable", "timeout", "auth") or e.code.startswith(
                "http_5"):
            budget.stop = True

    async def _paused(self) -> bool:
        raw = await self.repo.kv_get(KV_PAUSE)
        try:
            return bool(raw) and float(raw) > self.clock()
        except ValueError:
            return False

    async def _store_pause(self, provider: Any) -> None:
        remaining, reset_at = getattr(provider, "remaining", None), getattr(provider, "reset_at", None)
        if remaining is not None and remaining <= 0:
            until = reset_at if reset_at and reset_at > self.clock() else self.clock() + 6 * 3600
            await self.repo.kv_set(KV_PAUSE, str(until))

    # --- finish -------------------------------------------------------------------
    @staticmethod
    def _summarize(prog: dict, skip_reason: str | None) -> tuple[str, dict[str, list[str]]]:
        groups: dict[str, list[str]] = {k: [] for k in (EXISTING, WRITTEN, MISSING, SKIPPED, WOULD_WRITE, PENDING)}
        for v in (prog.get("videos") or {}).values():
            groups.setdefault(v["status"], []).append(v["label"])
        if skip_reason:
            return "skipped", groups
        ok = len(groups[EXISTING]) + len(groups[WRITTEN])
        if groups[MISSING]:
            return ("partial" if ok else "missing"), groups
        if groups[SKIPPED] or groups[WOULD_WRITE]:
            return "skipped", groups
        return "ok", groups

    async def _finalize(self, req: RequestRow, prog: dict, *, skip_reason: str | None = None) -> int:
        status, groups = self._summarize(prog, skip_reason)
        detail = {"subtitle_status": status, "written": len(groups[WRITTEN]), "existing": len(groups[EXISTING]),
                  "missing": len(groups[MISSING]), "skip_reason": skip_reason}
        try:
            row = await self.repo.transition(req.id, S.AVAILABLE, actor=ACTOR, expect=S.CHECKING_SUBTITLES,
                                             detail=detail, subtitle_status=status)
        except StaleState as e:
            log.info("%s moved on (%s); subtitle result discarded", req.public_id, e)
            await self.repo.kv_set(self._key(req), json.dumps({"done": True, "stale": True}))
            return 0
        await self.repo.kv_set(self._key(req), json.dumps({"done": True, "status": status, **detail}))
        await self._after_available(row, prog, status, groups, skip_reason)
        return 1

    async def _after_available(self, row: RequestRow, prog: dict, status: str, groups: dict[str, list[str]],
                               skip_reason: str | None) -> None:
        name = row.canonical_title or row.title
        if row.media_type == MediaType.TV.value and row.season is not None:
            name = (f"{name} {episode_code(row.season, row.episode)}" if row.episode is not None
                    else f"{name} Season {row.season}")
        videos = prog.get("videos") or {}
        try:
            await self.core.changed(row)
        except Exception:
            log.exception("status update failed for %s", row.public_id)
        if (self.core.users is not None and row.source == RequestSource.DISCORD.value
                and (self.s.discord_ping_on_available or self.s.discord_dm_on_available)):
            try:
                await self.core.users.notify_requester(
                    row, f"🎬 {name} has been imported and is ready to watch on Jellyfin!")
            except Exception:
                log.exception("requester notification failed for %s", row.public_id)
        if groups[WRITTEN] and self.bazarr is not None:
            try:
                if row.media_type == MediaType.MOVIE.value:
                    await self.bazarr.scan_disk_movie(int(row.arr_id))
                else:
                    await self.bazarr.scan_disk_series(int(row.arr_id))
            except Exception as e:  # noqa: BLE001 - best effort
                log.info("bazarr scan-disk failed for %s: %s", row.public_id, e)

        alert: str | None = None
        if status in ("missing", "partial"):
            reasons = {v["label"]: v.get("reason") or "" for v in videos.values() if v["status"] == MISSING}
            diagnostics = {
                "missing": groups[MISSING], "missing_count": len(groups[MISSING]),
                "total": len(videos), "existing": len(groups[EXISTING]), "written": len(groups[WRITTEN]),
                "reasons": reasons, "provider": self.s.subtitle_provider,
                "provider_status": prog.get("provider_status"), "attempted_match_count": prog.get("matches", 0),
                "downloads": prog.get("downloads", 0), "subtitle_status": status,
            }
            try:
                await emit(self.repo, code=EventCode.SUBTITLE_NOT_FOUND, severity=Severity.WARNING, request=row,
                           diagnostics=diagnostics, task="Explain why no valid original English SRT was found "
                           "and whether retrying later is worthwhile.", cooldown_s=self.s.event_cooldown_s,
                           detail_key="subtitles")
                self.core.wake.dispatch.set()
            except Exception:
                log.exception("could not emit SUBTITLE_NOT_FOUND for %s", row.public_id)
            shown = ", ".join(groups[MISSING][:8]) + ("…" if len(groups[MISSING]) > 8 else "")
            alert = (f"Subtitles {status} for {name} ({row.public_id}): no valid English SRT for "
                     f"{len(groups[MISSING])} of {len(videos)} file(s) [{shown}]. "
                     f"Provider status: {redact(str(prog.get('provider_status')), limit=40)}. "
                     "The media is available.")
        elif status == "skipped":
            if groups[WOULD_WRITE] and not skip_reason:
                alert = (f"DRY RUN: would write {len(groups[WOULD_WRITE])} subtitle files for {name} "
                         f"({row.public_id}).")
            elif skip_reason:
                alert = (f"Subtitles skipped for {name} ({row.public_id}): {redact(skip_reason, limit=80)}. "
                         "The media is available.")
        if alert and self.core.owner is not None:
            try:
                await self.core.owner.send_alert(alert, request=row)
            except Exception:
                log.exception("owner alert failed for %s", row.public_id)
