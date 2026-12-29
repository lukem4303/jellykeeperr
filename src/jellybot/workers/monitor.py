"""Download monitor (doc §4.2 steps 8-9). Read-only towards qBittorrent and *arr queues.

Owns QUEUED, DOWNLOADING, STALLED and IMPORTING. For each request with a
`download_id` it reads the *arr queue item (matched case-insensitively) and the
qBittorrent torrent (lower-case hash) and:

* records progress / ETA and `last_progress_at` (advanced only when progress rises);
* QUEUED -> DOWNLOADING once progress > 0; DOWNLOADING/QUEUED -> STALLED after
  `stall_timeout_s` without progress (one DOWNLOAD_STALLED event); STALLED ->
  DOWNLOADING when progress resumes;
* import phase (queue state importing/importPending/imported, or the queue item is
  gone and the file is present): IMPORTING, then CHECKING_SUBTITLES once Jellyfin
  shows the movie / every aired season episode. Jellyfin lagging is not a failure:
  after `import_timeout_s` an IMPORT_FAILED event is emitted and the request stays
  IMPORTING;
* importBlocked / failedPending -> IMPORT_FAILED event with sanitized status messages;
  tracked state `failed` -> FAILED + IMPORT_FAILED;
* IMPORTING past import_timeout_s with the queue item gone and no file on disk ->
  FAILED (error_code="import_failed") + owner alert, so the owner can /retry (F-06).

Restart rule (`reconcile`): a SEARCHING row with `release_guid` may already have
been grabbed before a crash. Its history is checked for that guid first; if a
`grabbed` record exists its downloadId is adopted and the row goes to QUEUED. A
new POST /release is never sent for such a row here.

Removals (owner decisions only, dry-run respected): a CANCELLED request that still
has a download_id gets its queue item and torrent removed once (`removed:<id>` marker).
A CANCELLED request with a release_guid but no download_id is resolved through history
first (F-02); if no grab shows within GRAB_WINDOW_S the owner is told once.

Internal errors (non-service exceptions) are counted per request; after `max_retries`
in a row the request is FAILED with error_code="internal_error" and the owner alerted (F-07).

R7 (whole-season request over episodes Jellyfin already had, `_season_hold`): once the download is complete and
Sonarr's own import pass has run, the existing-file rejections of the pack are force-imported once through manual
import. Until then the request cannot complete; a failure alerts once and never fails the request.

Nothing here depends on AI availability.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from ..core import Core, supersede_proposals
from ..db import RequestRow, StaleState
from ..dispatcher.events import emit
from ..models import EventCode, MediaType, Severity
from ..models import RequestState as S
from ..sanitize import redact
from ..services.base import ServiceError
from ..services.jellyfin import JellyfinClient
from ..services.normalize import QueueItem
from ..services.qbittorrent import QbitClient, TorrentInfo
from ..services.radarr import GRAB_WINDOW_S, RadarrClient
from ..services.sonarr import SonarrClient
from ..state_machine import can_transition

log = logging.getLogger(__name__)

IMPORT_REMINDER_S = 24 * 3600  # a stuck import alerts once, then one reminder after this long

ACTOR = "system"
MONITORED: tuple[str, ...] = (S.QUEUED.value, S.DOWNLOADING.value, S.STALLED.value, S.IMPORTING.value)
IMPORT_SIGNAL = frozenset({"importing", "importpending", "imported"})
IMPORT_BLOCKED = frozenset({"importblocked", "failedpending"})
PROGRESS_EPS = 1e-6
# R7 (season pack replaces existing episodes)
R7_GRACE_S = 60.0  # after completion, before forcing: lets Sonarr's own import pass finish first
R7_READY_TRACKED = frozenset({"importblocked", "importpending", "imported"})  # queue states after Sonarr's pass
# Rejection texts Sonarr gives a file that is not better than the episode file already on disk (matched lower-case).
R7_EXISTING_FILE_REASONS = ("not an upgrade", "not a quality upgrade", "not a custom format upgrade",
                            "existing file", "same quality")


def _int_or_none(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def r7_replaceable(item: dict, req: RequestRow) -> bool:
    """R7 selection of one Sonarr manual-import candidate: a file of this series and season, all of whose episodes are
    in the season, with at least one rejection and only "existing file is as good or better" rejections."""
    episodes = item.get("episodes")
    if not isinstance(episodes, list) or not episodes:
        return False
    if any(not isinstance(e, dict) or _int_or_none(e.get("id")) is None
           or _int_or_none(e.get("seasonNumber")) != int(req.season or -1) for e in episodes):
        return False
    series = item.get("series")
    if _int_or_none(series.get("id") if isinstance(series, dict) else None) != int(req.arr_id or -1):
        return False
    rejections = item.get("rejections")
    if not isinstance(rejections, list) or not rejections:
        return False
    for rej in rejections:
        reason = rej.get("reason") if isinstance(rej, dict) else rej
        text = str(reason or "").lower()
        if not any(marker in text for marker in R7_EXISTING_FILE_REASONS):
            return False
    return True


class MonitorWorker:
    def __init__(self, core: Core, radarr: RadarrClient | None, sonarr: SonarrClient | None,
                 qbit: QbitClient | None, jellyfin: JellyfinClient | None):
        self.core = core
        self.repo = core.repo
        self.s = core.s
        self.radarr = radarr
        self.sonarr = sonarr
        self.qbit = qbit
        self.jellyfin = jellyfin
        self._errors: dict[int, int] = {}  # consecutive internal errors per request (reset on success)

    # -- loop -------------------------------------------------------------------------
    async def run(self, stop: asyncio.Event) -> None:
        try:
            await self.reconcile()
        except Exception:
            log.exception("monitor reconcile failed")
        while not stop.is_set():
            try:
                await self.tick()
            except Exception:
                log.exception("monitor tick failed")
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.s.monitor_interval_s)
            except TimeoutError:
                pass

    async def tick(self) -> None:
        await self._cancelled_removals()
        rows = await self.repo.list_by_state(MONITORED)
        if not rows:
            return
        torrents = await self._torrents([r.download_id for r in rows if r.download_id])
        queues: dict[tuple[str, int], list[QueueItem]] = {}
        for req in rows:
            try:
                await self._check(req, torrents, queues)
            except StaleState as e:
                log.info("%s moved on (%s); skipping", req.public_id, e)
            except ServiceError as e:
                log.warning("%s: %s error %s; will retry next tick", req.public_id, e.service, e.code)
            except Exception:
                log.exception("monitor error on %s", req.public_id)
                await self._internal_error(req)
            else:
                self._errors.pop(req.id, None)

    async def _internal_error(self, req: RequestRow) -> None:
        """F-07: count a non-service exception; after max_retries in a row, fail the request once."""
        n = self._errors.get(req.id, 0) + 1
        self._errors[req.id] = n
        if n < self.s.max_retries:
            return
        self._errors.pop(req.id, None)
        cur = await self.repo.get(req.id)
        if cur is None or not can_transition(cur.state_enum, S.FAILED):
            return
        try:
            new = await self._move(cur, S.FAILED, fields={
                "error_code": "internal_error",
                "error_message": f"Internal error after {n} attempt(s); see the logs."})
        except StaleState:
            return
        await self._alert(f"{cur.public_id}: internal error after {n} attempt(s); the request was failed.", new)

    async def reconcile(self) -> int:
        """Startup adoption of grabs that happened before a restart (never grabs anything).

        Rule: for GRABBING rows with `release_guid`, the *arr history is consulted for
        that guid. A `grabbed` record means the grab already happened: its downloadId is
        adopted and the row moves to QUEUED. No record means the pipeline may grab again
        (it clears the stale guid itself). Returns the number adopted.
        """
        adopted = 0
        for req in await self.repo.list_by_state([S.GRABBING.value]):
            if not (req.release_guid and req.arr_id):
                continue
            try:
                dl = await self._find_grab(req, req.release_guid)
            except ServiceError as e:
                log.info("reconcile: history unavailable for %s (%s)", req.public_id, e.code)
                continue
            if not dl:
                continue
            try:
                await self._move(req, S.QUEUED, fields=self._queued_fields(dl),
                                 detail={"adopted_after_restart": True, "download_id": dl})
            except StaleState:
                continue  # the pipeline or an owner moved it meanwhile
            await supersede_proposals(self.repo, req.id)
            adopted += 1
        return adopted

    # -- per request --------------------------------------------------------------------
    async def _check(self, req: RequestRow, torrents: dict[str, TorrentInfo],
                     queues: dict[tuple[str, int], list[QueueItem]]) -> None:
        if not req.download_id:
            await self._check_without_download_id(req)
            return
        req = await self.repo.get(req.id) or req
        if req.state_enum not in (S.QUEUED, S.DOWNLOADING, S.STALLED, S.IMPORTING):
            return
        qi = await self._queue_item(req, queues)
        ti = torrents.get(req.download_id.lower())
        progress, eta = self._progress(ti, qi)
        now = time.time()
        fields = self._progress_fields(req, progress, eta, now)
        increased = progress is not None and progress > (req.progress or 0.0) + PROGRESS_EPS
        tracked = qi.tracked_state if qi else ""

        if qi is not None and tracked == "failed":
            await self._move(req, S.FAILED, fields={**fields, "error_code": "download_failed",
                                                    "error_message": redact(qi.error_message or
                                                                            "download failed", limit=200)})
            req = await self.repo.get(req.id)
            assert req
            await self._emit_import_failed(req, "download_failed", qi)
            return

        # R7: while a season pack's replacement of existing episodes is pending, the request cannot complete and the
        # pack's expected "not an upgrade" rejections are not reported as import failures.
        hold = await self._season_hold(req, qi, progress, now)
        if qi is not None and tracked in IMPORT_BLOCKED:
            req = await self._ensure_importing(req, fields)
            if not hold and await self._r7_declined(req) and await self._files_complete(req) \
                    and await self._jellyfin_has(req):
                await self._move(req, S.CHECKING_SUBTITLES)  # the leftover blocked items are not needed
                return
            if not hold:
                await self._emit_import_failed(req, "import_blocked", qi)
            return

        import_phase = req.state_enum is S.IMPORTING or (qi is not None and tracked in IMPORT_SIGNAL)
        if not import_phase and qi is None and await self._files_complete(req):
            import_phase = True  # queue item gone and the file is on disk
        if import_phase:
            req = await self._ensure_importing(req, fields)
            if not hold and await self._files_complete(req) and await self._jellyfin_has(req):
                await self._move(req, S.CHECKING_SUBTITLES)
                return
            await self._import_timeout(req, qi)
            return

        await self._download_phase(req, progress, increased, now, fields, ti, qi)

    async def _check_without_download_id(self, req: RequestRow) -> None:
        """A QUEUED request whose grab was not visible yet (see pipeline._poll_grab)."""
        if not (req.release_guid and req.arr_id):
            return
        dl = await self._find_grab(req, req.release_guid)
        if dl:
            await self.repo.update_fields(req.id, download_id=dl)
            return
        if req.state_enum is not S.QUEUED:
            return
        since = req.last_progress_at or req.updated_at
        if time.time() - since >= self.s.stall_timeout_s:
            await self._emit_stalled(req, progress=0.0, seconds=time.time() - since, ti=None, qi=None,
                                     detail_key="grab_not_visible")

    async def _download_phase(self, req: RequestRow, progress: float | None, increased: bool, now: float,
                              fields: dict[str, Any], ti: TorrentInfo | None, qi: QueueItem | None) -> None:
        state = req.state_enum
        last = req.last_progress_at or now
        if state is S.QUEUED and progress is not None and progress > 0:
            await self._move(req, S.DOWNLOADING, fields=fields)
            return
        if state is S.STALLED and increased:
            await self._move(req, S.DOWNLOADING, fields=fields)
            return
        if state in (S.DOWNLOADING, S.QUEUED) and not increased and now - last >= self.s.stall_timeout_s:
            if state is S.DOWNLOADING:
                new = await self._move(req, S.STALLED, fields=fields)
            else:
                await self._update(req, fields)
                new = req
            await self._emit_stalled(new, progress=progress, seconds=now - last, ti=ti, qi=qi)
            return
        await self._update(req, fields)
        if "progress" in fields and (increased or "eta_seconds" in fields):
            # Progress-only change: refresh the Discord status message (its own throttle limits edit rate).
            fresh = await self.repo.get(req.id)
            if fresh is not None:
                try:
                    await self.core.changed(fresh)
                except Exception:
                    log.exception("status update failed for %s", req.public_id)

    # -- R7: a season pack replaces the episodes Jellyfin already has ----------------------------
    async def _season_hold(self, req: RequestRow, qi: QueueItem | None, progress: float | None, now: float) -> bool:
        """True while the R7 replacement is pending for this whole-season request (it must not complete yet).

        Applies only to a TV season request that has kv `existing_episodes:<id>` and no `override_done:<id>`. Once the
        download is complete, Sonarr's own import pass has run (queue item gone, or importBlocked / importPending /
        imported) and `R7_GRACE_S` have passed since completion was first seen, the existing-file rejections are
        force-imported once. The tick that does this also holds.
        """
        if req.media_type != MediaType.TV.value or req.episode is not None or req.season is None or not req.arr_id:
            return False
        if await self.repo.kv_get(f"override_done:{req.id}") or not await self._existing_episodes(req.id):
            return False
        if not self._download_complete(req, qi, progress):
            return False
        since = await self._complete_since(req.id, now)
        if qi is not None and qi.tracked_state not in R7_READY_TRACKED:
            return True  # Sonarr has not run its own import pass yet
        if now - since < R7_GRACE_S:
            return True
        await self._replace_existing(req)
        return True

    async def _r7_declined(self, req: RequestRow) -> bool:
        """R7 was decided without replacing anything (no replaceable file, or the command failed)."""
        return (await self.repo.kv_get(f"override_done:{req.id}")) in ("none", "failed")

    @staticmethod
    def _download_complete(req: RequestRow, qi: QueueItem | None, progress: float | None) -> bool:
        if progress is not None and progress >= 1.0 - PROGRESS_EPS:
            return True
        tracked = qi.tracked_state if qi else ""
        return req.state_enum is S.IMPORTING or tracked in IMPORT_SIGNAL or tracked in IMPORT_BLOCKED

    async def _complete_since(self, request_id: int, now: float) -> float:
        """When completion was first seen (kv `download_complete_at:<id>`); the grace period counts from there."""
        raw = await self.repo.kv_get(f"download_complete_at:{request_id}")
        try:
            if raw:
                return float(raw)
        except ValueError:
            pass
        await self.repo.kv_set(f"download_complete_at:{request_id}", str(now))
        return now

    async def _existing_episodes(self, request_id: int) -> list[int]:
        """Episodes Jellyfin already had when the season card was sent (kv `existing_episodes:<id>`)."""
        raw = await self.repo.kv_get(f"existing_episodes:{request_id}")
        try:
            value = json.loads(raw) if raw else []
        except ValueError:
            return []
        return value if isinstance(value, list) else []

    async def _replace_existing(self, req: RequestRow) -> None:
        """Force the pack's existing-file rejections through Sonarr's manual import. At most once: kv `override_done`
        is set to "running" before the command is posted and to the command id (or "none" / "failed") afterwards.
        A failure alerts the owner once and never fails the request."""
        await self.repo.kv_set(f"override_done:{req.id}", "running")
        title = redact(req.canonical_title or req.title, limit=120)
        try:
            arr = self.sonarr_client()
            candidates = await arr.manual_import_candidates(req.download_id or "", int(req.arr_id or 0))
            picked = [c for c in candidates if r7_replaceable(c, req)]
            if not picked:
                await self.repo.kv_set(f"override_done:{req.id}", "none")
                return
            command_id = await arr.force_import(picked, req.download_id or "")
        except ServiceError as e:
            await self._replace_failed(req, e.code)
            return
        except Exception:
            log.exception("R7 replacement failed for %s", req.public_id)
            await self._replace_failed(req, "internal error")
            return
        await self.repo.kv_set(f"override_done:{req.id}", str(command_id))
        episodes = sum(len(c.get("episodes") or []) for c in picked)
        log.info("R7: replacing %d existing episode files with the season pack", len(picked))
        await self._alert(f"♻️ R7 {title} S{int(req.season or 0):02d}: replaced {episodes} existing episodes with the "
                          "approved pack (old files deleted by Sonarr).", req)

    async def _replace_failed(self, req: RequestRow, reason: str) -> None:
        await self.repo.kv_set(f"override_done:{req.id}", "failed")
        await self._alert(f"⚠️ R7: couldn't replace existing episodes ({reason}); the pack's other episodes imported "
                          "normally", req)

    # -- import / verification -------------------------------------------------------------
    async def _files_complete(self, req: RequestRow) -> bool:
        """Movie: a file exists. Single episode: that episode has a file. TV season: at least as many episode files
        as aired episodes of the season."""
        if not req.arr_id:
            return False
        if req.media_type == MediaType.MOVIE.value:
            return bool(await self.radarr_client().get_movie_files(req.arr_id))
        if req.season is None:
            return False
        arr = self.sonarr_client()
        if req.episode is not None:
            return await arr.episode_has_file(req.arr_id, req.season, req.episode)
        expected = await arr.expected_episode_count(req.arr_id, req.season)
        if expected <= 0:
            return False
        return len(await arr.get_episode_files(req.arr_id, req.season)) >= expected

    async def _jellyfin_has(self, req: RequestRow) -> bool:
        """Jellyfin shows the title (every expected episode for TV). Not configured -> not checked (True)."""
        jf = self.jellyfin
        if jf is None or not jf.configured:
            return True
        try:
            if req.media_type == MediaType.MOVIE.value:
                return await jf.find_movie(req.tmdb_id, req.canonical_title or req.title, req.year) is not None
            if req.episode is not None:
                item = await jf.find_series(title=req.canonical_title or req.title, tvdb_id=req.tvdb_id,
                                            tmdb_id=req.tmdb_id)
                return bool(item) and await jf.episode_present(str(item["Id"]), req.season, req.episode)
            expected = await self.sonarr_client().expected_episode_count(req.arr_id, req.season)
            item = await jf.find_series(title=req.canonical_title or req.title, tvdb_id=req.tvdb_id,
                                        tmdb_id=req.tmdb_id)
            return bool(item) and await jf.episode_count(str(item["Id"]), req.season) >= expected
        except ServiceError as e:
            log.info("jellyfin check failed for %s: %s", req.public_id, e.code)
            return False

    async def _ensure_importing(self, req: RequestRow, fields: dict[str, Any]) -> RequestRow:
        if req.state_enum is S.IMPORTING:
            await self._update(req, fields)
            fresh = await self.repo.get(req.id)
            assert fresh
            return fresh
        await self.repo.kv_set(f"import_since:{req.id}", str(time.time()))
        return await self._move(req, S.IMPORTING, fields=fields)

    async def _import_timeout(self, req: RequestRow, qi: QueueItem | None) -> None:
        since_raw = await self.repo.kv_get(f"import_since:{req.id}")
        if since_raw is None:
            since = time.time()
            await self.repo.kv_set(f"import_since:{req.id}", str(since))
        else:
            since = float(since_raw)
        waited = time.time() - since
        if waited < self.s.import_timeout_s:
            return
        if qi is None and not await self._files_complete(req):
            # F-06: the *arr no longer tracks the import and nothing was imported -> nothing will happen.
            await self._fail_stuck_import(req, waited)
            return
        if not await self._alert_due(req, "import_timeout"):
            return
        await self._emit(
            EventCode.IMPORT_FAILED, Severity.ERROR, req,
            {"reason": "jellyfin_not_showing", "waited_s": int(waited), "state": req.state,
             "media_type": req.media_type, "season": req.season},
            "Check whether the import finished on disk and whether Jellyfin has scanned the files; "
            "the request stays importing until Jellyfin shows it.",
            detail_key="import_timeout",
        )

    async def _fail_stuck_import(self, req: RequestRow, waited: float) -> None:
        """IMPORTING -> FAILED (import_failed) once; the owner can /retry from there."""
        cur = await self.repo.get(req.id)
        if cur is None or cur.state_enum is not S.IMPORTING:
            return
        try:
            new = await self._move(cur, S.FAILED, fields={
                "error_code": "import_failed",
                "error_message": "The import did not complete: the *arr queue item is gone and no file exists."})
        except StaleState:
            return
        await self._emit(
            EventCode.IMPORT_FAILED, Severity.ERROR, new,
            {"reason": "queue_item_gone_no_file", "waited_s": int(waited), "state": S.FAILED.value,
             "media_type": req.media_type, "season": req.season},
            "The import never completed. Tell the owner it can be retried with /retry.",
            detail_key="import_stuck",
        )
        await self._alert(f"{new.public_id}: the import never completed (the *arr queue item is gone and no "
                          "file exists); the request is failed. Use /retry to search again.", new)

    # -- events ----------------------------------------------------------------------------
    async def _emit_stalled(self, req: RequestRow, *, progress: float | None, seconds: float,
                            ti: TorrentInfo | None, qi: QueueItem | None, detail_key: str = "") -> None:
        await self._emit(
            EventCode.DOWNLOAD_STALLED, Severity.WARNING, req,
            {"progress": progress, "seconds_without_progress": int(seconds),
             "qbit_state": ti.state if ti else None, "seeds": ti.num_seeds if ti else None,
             "queue_status": qi.status if qi else None,
             "queue_messages": list(qi.status_messages[:5]) if qi else []},
            "Explain whether the torrent has seeders or peers, and whether to wait or search for an alternative.",
            detail_key=detail_key,
        )

    async def _alert_due(self, req: RequestRow, kind: str) -> bool:
        """Per-request alert budget for a condition that can persist for hours: the first alert, then one reminder
        once `IMPORT_REMINDER_S` has passed, then silence (the condition is still visible in /status and the UI)."""
        key = f"alerted:{kind}:{req.id}"
        raw = await self.repo.kv_get(key)
        now = time.time()
        try:
            count, last = (int(raw.split(",")[0]), float(raw.split(",")[1])) if raw else (0, 0.0)
        except (ValueError, IndexError):
            count, last = 0, 0.0
        if count >= 2 or (count == 1 and now - last < IMPORT_REMINDER_S):
            return False
        await self.repo.kv_set(key, f"{count + 1},{now}")
        return True

    async def _emit_import_failed(self, req: RequestRow, reason: str, qi: QueueItem) -> None:
        if not await self._alert_due(req, f"import_failed:{reason}"):
            return
        await self._emit(
            EventCode.IMPORT_FAILED, Severity.ERROR, req,
            {"reason": reason, "tracked_state": qi.tracked_state, "queue_status": qi.status,
             "status_messages": [redact(m, limit=300) for m in qi.status_messages[:10]]},
            "Diagnose the *arr import problem from the status messages and suggest a safe next step.",
            detail_key=reason,
        )

    async def _emit(self, code: EventCode, severity: Severity, req: RequestRow, diagnostics: dict[str, Any],
                    task: str, *, detail_key: str = "") -> str | None:
        eid = await emit(self.repo, code=code, severity=severity, request=req, diagnostics=diagnostics, task=task,
                         cooldown_s=self.s.event_cooldown_s, detail_key=detail_key)
        if eid:
            self.core.wake.dispatch.set()
        return eid

    async def _alert(self, text: str, req: RequestRow | None = None) -> None:
        if self.core.owner is None:
            log.warning("owner alert (no notifier): %s", text)
            return
        try:
            await self.core.owner.send_alert(text, request=req)
        except Exception:
            log.exception("owner alert failed")

    # -- owner-cancelled downloads ----------------------------------------------------------
    async def _cancelled_removals(self) -> None:
        for req in await self.repo.list_by_state([S.CANCELLED.value]):
            if await self.repo.kv_get(f"removed:{req.id}") or await self.repo.kv_get(f"cancel_unresolved:{req.id}"):
                continue
            if self.s.dry_run:
                if req.download_id:
                    log.info("dry run: would remove cancelled download of %s from the queue", req.public_id)
                continue
            download_id = req.download_id
            if not download_id:
                if not (req.release_guid and req.arr_id):
                    continue
                download_id = await self._resolve_cancelled_grab(req)
                if not download_id:
                    continue
            try:
                await self._arr(req).remove_queue_item(download_id, blocklist=False, arr_id=req.arr_id)
            except ServiceError as e:
                log.info("cancel removal for %s pending: %s", req.public_id, e.code)
                continue
            await self.repo.kv_set(f"removed:{req.id}", "1")

    async def _resolve_cancelled_grab(self, req: RequestRow) -> str | None:
        """F-02: a CANCELLED request whose grab was never correlated. Resolve it through history first.

        Returns the download id when found (and persists it). After GRAB_WINDOW_S without a grab the owner is
        told once and the request is no longer polled.
        """
        try:
            dl = await self._find_grab(req, req.release_guid)
        except ServiceError as e:
            log.info("cancelled grab of %s: history unavailable (%s)", req.public_id, e.code)
            return None
        if dl:
            await self.repo.update_fields(req.id, download_id=dl)
            return dl
        if time.time() - req.updated_at >= GRAB_WINDOW_S:
            await self.repo.kv_set(f"cancel_unresolved:{req.id}", "1")
            await self._alert(f"{req.public_id}: cancelled, but no grab was visible in the *arr history. If a "
                              "download appears in the queue, remove it by hand.", req)
        return None

    # -- helpers ----------------------------------------------------------------------------------
    def radarr_client(self) -> RadarrClient:
        if self.radarr is None or not self.radarr.configured:
            raise ServiceError("radarr", "not_configured", "radarr is not configured")
        return self.radarr

    def sonarr_client(self) -> SonarrClient:
        if self.sonarr is None or not self.sonarr.configured:
            raise ServiceError("sonarr", "not_configured", "sonarr is not configured")
        return self.sonarr

    def _arr(self, req: RequestRow) -> RadarrClient | SonarrClient:
        return self.radarr_client() if req.media_type == MediaType.MOVIE.value else self.sonarr_client()

    async def _find_grab(self, req: RequestRow, guid: str) -> str | None:
        if req.media_type == MediaType.MOVIE.value:
            return await self.radarr_client().find_grab(req.arr_id, guid)
        return await self.sonarr_client().find_grab(req.arr_id, guid, season=req.season)

    async def _queue_item(self, req: RequestRow, cache: dict[tuple[str, int], list[QueueItem]]) -> QueueItem | None:
        key = (req.media_type, int(req.arr_id or 0))
        if key not in cache:
            arr = self._arr(req)
            cache[key] = await arr.queue_for(req.arr_id)
        wanted = req.download_id.lower()
        return next((q for q in cache[key] if q.download_id.lower() == wanted), None)

    async def _torrents(self, hashes: list[str]) -> dict[str, TorrentInfo]:
        if self.qbit is None or not self.qbit.configured or not hashes:
            return {}
        try:
            return await self.qbit.torrents(hashes)
        except ServiceError as e:
            log.info("qbittorrent unavailable for monitoring: %s", e.code)
            return {}

    @staticmethod
    def _progress(ti: TorrentInfo | None, qi: QueueItem | None) -> tuple[float | None, int | None]:
        if ti is not None:
            return ti.progress, ti.eta
        if qi is not None:
            return qi.progress, qi.timeleft_s
        return None, None

    @staticmethod
    def _progress_fields(req: RequestRow, progress: float | None, eta: int | None, now: float) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        if progress is not None:
            fields["progress"] = progress
            if progress > (req.progress or 0.0) + PROGRESS_EPS or req.last_progress_at is None:
                fields["last_progress_at"] = now
        if eta != req.eta_seconds:
            fields["eta_seconds"] = eta
        return fields

    @staticmethod
    def _queued_fields(download_id: str) -> dict[str, Any]:
        return {"retries": 0, "error_code": None, "error_message": None, "progress": 0.0, "eta_seconds": None,
                "last_progress_at": time.time(), "download_id": download_id}

    async def _update(self, req: RequestRow, fields: dict[str, Any]) -> None:
        if fields:
            await self.repo.update_fields(req.id, **fields)

    async def _move(self, req: RequestRow, target: S, *, fields: dict[str, Any] | None = None,
                    detail: Any = None) -> RequestRow:
        """Compare-and-set transition (expects the state the row had when read), then notify."""
        new = await self.repo.transition(req.id, target, actor=ACTOR, expect=req.state_enum, detail=detail,
                                         **(fields or {}))
        await self.core.changed(new)
        return new
