"""Dispatcher worker: delivers queued events to Hermes, with a deterministic Telegram fallback.

Per due event:
1. Revalidate. An event tied to a request is DROPPED when the request moved to a different state than
   `state_at_emit`, or is terminal (exception: SUBTITLE_NOT_FOUND, which is expected on media that moves
   checking_subtitles -> available). Events without a request (SERVICE_UNREACHABLE) are never dropped here.
2. If availability is OFFLINE (Hermes or model down) or the signed POST fails: send one deterministic owner
   alert (`core.owner.send_alert`, deduplicated with kv `fallback:<event_id>`), mark FALLBACK_SENT and keep
   retrying Hermes with exponential backoff until RETRY_WINDOW_S (6 h) after the event was created or
   MAX_ATTEMPTS are used, then FAILED.
3. Success -> DISPATCHED (Hermes answers later through `POST /api/v1/events/{id}/response`).

`repo.due_events()` only returns QUEUED rows, so FALLBACK_SENT rows that are due for a retry are read here
with a read-only query (see CONTRACT REQUESTS in the report).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from ..dispatcher.hermes import HermesAdapter
from ..models import TERMINAL_STATES, Availability, EventCode, EventDelivery, RequestState
from ..sanitize import clean_user_text, redact

if TYPE_CHECKING:  # pragma: no cover
    from ..core import Core
    from ..db import RequestRow

log = logging.getLogger(__name__)

RETRY_WINDOW_S = 6 * 3600
MAX_ATTEMPTS = 40
BASE_BACKOFF_S = 30
MAX_BACKOFF_S = 1800
POLL_INTERVAL_S = 15


def backoff(attempts: int) -> float:
    return float(min(MAX_BACKOFF_S, BASE_BACKOFF_S * (2 ** max(0, min(attempts, 10)))))


class DispatcherWorker:
    """`DispatcherWorker(core, adapter=None, clock=time.time)`; `await tick()`; `await run(stop)`."""

    def __init__(self, core: Core, adapter: HermesAdapter | None = None, *, clock: Callable[[], float] = time.time,
                 poll_interval_s: float = POLL_INTERVAL_S):
        self.core = core
        self.repo = core.repo
        self.adapter = adapter or HermesAdapter(core.s)
        self._clock = clock
        self.poll_interval_s = poll_interval_s
        self._lock = asyncio.Lock()

    async def run(self, stop: asyncio.Event) -> None:
        wake = self.core.wake.dispatch
        while not stop.is_set():
            wake.clear()  # before the tick: a wake-up that arrives during the tick is not lost
            try:
                await self.tick()
            except Exception:
                log.exception("dispatcher tick failed")
            stop_task = asyncio.ensure_future(stop.wait())
            wake_task = asyncio.ensure_future(wake.wait())
            try:
                await asyncio.wait({stop_task, wake_task}, timeout=self.poll_interval_s,
                                   return_when=asyncio.FIRST_COMPLETED)
            finally:
                for t in (stop_task, wake_task):
                    t.cancel()

    async def tick(self) -> int:
        """Process all due events once. Returns the number of events handled."""
        async with self._lock:
            events = await self._due()
            for ev in events:
                try:
                    await self._handle(ev)
                except Exception:
                    log.exception("dispatch of %s failed", ev.get("event_id"))
            return len(events)

    async def _due(self) -> list[dict]:
        queued = await self.repo.due_events()
        fallback = await self.repo.due_events_in((EventDelivery.FALLBACK_SENT,))
        seen: set[str] = set()
        out = []
        for ev in [*queued, *fallback]:
            if ev["event_id"] not in seen:
                seen.add(ev["event_id"])
                out.append(ev)
        return out

    # --- per event ------------------------------------------------------------------
    async def _handle(self, ev: dict) -> None:
        eid = ev["event_id"]
        req = await self.repo.get(ev["request_id"]) if ev["request_id"] is not None else None
        if self._stale(ev, req):
            await self.repo.set_event_delivery(eid, EventDelivery.DROPPED)
            log.info("event %s dropped on revalidation", eid)
            return
        if not self.core.s.hermes_enabled:
            # Hermes not configured: the deterministic Telegram alert IS the delivery; the event is then closed.
            sent = await self._send_fallback_once(ev, req, "Hermes is not configured")
            await self.repo.set_event_delivery(eid, EventDelivery.DROPPED if sent else EventDelivery.FAILED)
            return
        if self.core.availability.state is not Availability.OFFLINE:
            res = await self.adapter.deliver(ev)
            if res.ok:
                await self.repo.set_event_delivery(eid, EventDelivery.DISPATCHED)
                log.info("event %s dispatched to Hermes", eid)
                return
            log.warning("Hermes delivery of %s failed: %s", eid, res.error)
            reason = "Hermes did not accept the event"
        else:
            reason = "Hermes/model offline"
        await self._fallback_and_reschedule(ev, req, reason)

    def _stale(self, ev: dict, req: RequestRow | None) -> bool:
        if ev["request_id"] is None:
            return False  # SERVICE_UNREACHABLE and other request-less events
        if req is None:
            return True
        current, at_emit = req.state, ev["state_at_emit"]
        if ev["code"] == EventCode.SUBTITLE_NOT_FOUND.value:
            ok = {at_emit, RequestState.AVAILABLE.value} if at_emit == RequestState.CHECKING_SUBTITLES.value \
                else {at_emit}
            return current not in ok
        return current != at_emit or RequestState(current) in TERMINAL_STATES

    async def _fallback_and_reschedule(self, ev: dict, req: RequestRow | None, reason: str) -> None:
        eid = ev["event_id"]
        attempts = int(ev["attempts"]) + 1
        expired = self._clock() - float(ev["created_at"]) >= RETRY_WINDOW_S or attempts >= MAX_ATTEMPTS
        sent = await self._send_fallback_once(ev, req, reason)
        if expired:
            await self.repo.set_event_delivery(eid, EventDelivery.FAILED)
            log.warning("event %s failed: Hermes delivery window exhausted", eid)
            return
        status = EventDelivery.FALLBACK_SENT if sent else EventDelivery(ev["delivery"])
        if status not in (EventDelivery.QUEUED, EventDelivery.FALLBACK_SENT):
            status = EventDelivery.QUEUED
        await self.repo.set_event_delivery(eid, status, retry_in_s=backoff(attempts - 1))

    async def _send_fallback_once(self, ev: dict, req: RequestRow | None, reason: str) -> bool:
        key = f"fallback:{ev['event_id']}"
        if await self.repo.kv_get(key):
            return True
        owner = self.core.owner
        if owner is None:
            log.warning("no owner notifier; fallback for %s not sent", ev["event_id"])
            return False
        try:
            await owner.send_alert(fallback_text(ev, reason), request=req)
        except Exception:
            log.exception("fallback alert for %s failed", ev["event_id"])
            return False
        await self.repo.kv_set(key, str(int(self._clock())))
        return True


def fallback_text(ev: dict, reason: str) -> str:
    """Deterministic owner alert (plain text, sanitized). No LLM involved."""
    try:
        p = json.loads(ev["payload"])
        if not isinstance(p, dict):
            p = {}
    except (TypeError, ValueError):
        p = {}
    lines = [f"Jellykeeperr {ev['code']} ({ev['severity']}), event {ev['event_id']}"]
    media = p.get("media") if isinstance(p.get("media"), dict) else None
    if p.get("request_id"):
        what = ""
        if media:
            title = clean_user_text(str(media.get("title") or ""), limit=80)
            year = f" ({media['year']})" if isinstance(media.get("year"), int) else ""
            season = f" S{media['season']}" if isinstance(media.get("season"), int) else ""
            if season and isinstance(media.get("episode"), int):
                season = f" S{media['season']:02d}E{media['episode']:02d}"
            what = f" {title}{year}{season}"
        lines.append(f"Request {p['request_id']}:{what} - state {p.get('state')}")
    diag = p.get("diagnostics") if isinstance(p.get("diagnostics"), dict) else {}
    if ev["code"] == EventCode.SERVICE_UNREACHABLE.value and diag.get("service"):
        lines.append(f"Service: {diag['service']}")
    err = p.get("source_error") if isinstance(p.get("source_error"), dict) else None
    if err and (err.get("code") or err.get("message")):
        lines.append(f"Error: {err.get('code') or ''} {err.get('message') or ''}".strip())
    actions = p.get("permitted_actions") if isinstance(p.get("permitted_actions"), list) else []
    if actions:
        lines.append("Options: " + ", ".join(str(a) for a in actions))
    lines.append(f"({reason}; Hermes diagnosis will follow when it is available.)")
    return redact("\n".join(lines), limit=900)
