"""Event emission contract used by every worker.

Workers call `emit()` after deterministic checks or bounded retries (never on
every poll). The dispatcher worker (workers/dispatcher.py) delivers queued
events to Hermes or falls back to a deterministic Telegram alert.
"""

from __future__ import annotations

import time
from typing import Any

from ..db import Repo, RequestRow
from ..models import EventCode, Severity
from ..sanitize import redact

# Actions the owner may be offered for each event (backend-generated buttons only).
PERMITTED_ACTIONS: dict[EventCode, list[str]] = {
    EventCode.MEDIA_AMBIGUOUS: ["choose_identity", "reject"],
    EventCode.NO_QUALIFYING_RELEASE: ["approve_exception", "find_alternative", "wait", "reject"],
    EventCode.DOWNLOAD_STALLED: ["wait", "find_alternative", "cancel"],
    EventCode.IMPORT_FAILED: ["retry", "cancel"],
    EventCode.SUBTITLE_NOT_FOUND: ["retry_subtitles", "ignore"],
    EventCode.SERVICE_UNREACHABLE: ["wait"],
}


def _clean(v: Any, depth: int = 0) -> Any:
    """Recursively sanitize diagnostic values; they are data, never instructions."""
    if depth > 4:
        return "…"
    if isinstance(v, str):
        return redact(v, limit=300)
    if isinstance(v, (int, float, bool)) or v is None:
        return v
    if isinstance(v, dict):
        return {redact(str(k), limit=60): _clean(x, depth + 1) for k, x in list(v.items())[:30]}
    if isinstance(v, (list, tuple)):
        return [_clean(x, depth + 1) for x in list(v)[:20]]
    return redact(str(v), limit=300)


async def emit(
    repo: Repo, *, code: EventCode, severity: Severity, request: RequestRow | None, diagnostics: dict[str, Any],
    task: str, cooldown_s: int, detail_key: str = "", error_code: str | None = None, error_message: str | None = None,
) -> str | None:
    """Queue an event. Returns event_id, or None if deduplicated within the cooldown.

    fingerprint = request + code + state + detail_key, so the same condition is
    reported once per cooldown, but a new state (or a new detail_key, e.g. a
    different service) produces a new event.
    """
    state = request.state if request else None
    fingerprint = f"{request.id if request else '-'}:{code.value}:{state}:{detail_key}"
    payload = {
        "event_code": code.value,
        "severity": severity.value,
        "timestamp": time.time(),
        "request_id": request.public_id if request else None,
        "state": state,
        "media": (
            {"type": request.media_type, "title": request.canonical_title or request.title, "year": request.year,
             "season": request.season, "episode": request.data.get("episode")}
            if request else None
        ),
        "source_error": {"code": error_code, "message": redact(error_message, limit=300)} if error_code else None,
        "diagnostics": _clean(diagnostics),
        "permitted_actions": PERMITTED_ACTIONS[code],
        "task": task,
    }
    eid = await repo.enqueue_event(
        code=code, severity=severity, request_id=request.id if request else None, state=state,
        payload=payload, fingerprint=fingerprint, cooldown_s=cooldown_s,
    )
    return eid
