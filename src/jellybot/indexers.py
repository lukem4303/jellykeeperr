"""Indexer gate for intake and the pipeline: "every indexer is down" -> one self-heal -> owner alert.

Radarr/Sonarr disable all their indexers after repeated failures, and then nothing can be searched. The guard
checks the *arr first. Only when no indexer is usable does it ask the *arr to re-test them (Test All), at most once
per HEAL_COOLDOWN_S per service, and re-checks. It never raises: an *arr error becomes ok=False (unreachable).
Owner alerts and events are sent by the caller (core / pipeline), not here.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .config import Settings
from .db import Repo
from .models import MediaType
from .services.base import ServiceError
from .services.radarr import ArrClient

log = logging.getLogger(__name__)

HEAL_COOLDOWN_S = 900.0  # Test All runs at most once per service in this window
ALERT_COOLDOWN_S = 900.0  # owner "indexers down" alert at most once per service in this window
MAX_LISTED_FAILURES = 6
REFUSED_MESSAGE = ("Searching is temporarily unavailable (the download indexers are down). "
                   "The owner has been notified — please try again later.")
_SERVICE_BY_TYPE = {MediaType.MOVIE.value: "radarr", MediaType.TV.value: "sonarr"}
_NAME = {"radarr": "Radarr", "sonarr": "Sonarr"}


@dataclass(slots=True)
class IndexerCheck:
    ok: bool
    service: str
    working: int = 0  # indexers usable right now (0 when ok=False)
    healed: bool = False  # Test All brought at least one indexer back
    failing: list[str] = field(default_factory=list)  # "name — error" for each indexer still failing
    message: str = ""  # short reason, for logs and diagnostics only
    heal_attempted: bool = False  # Test All ran during this check
    tested_at: float = 0.0  # when the most recent Test All ran (0 = never)
    unreachable: bool = False  # the *arr itself failed; not an indexer outage


class IndexerGuard:
    def __init__(self, settings: Settings, repo: Repo, arr_by_type: dict[str, ArrClient], *,
                 clock: Callable[[], float] = time.time):
        self.s = settings
        self.repo = repo
        self.arrs = arr_by_type  # {"movie": RadarrClient, "tv": SonarrClient}; a missing entry = not configured
        self.clock = clock

    async def ensure(self, media_type: MediaType | str, *, label: str = "") -> IndexerCheck:
        key = MediaType(media_type).value
        arr = self.arrs.get(key)
        service = arr.service if arr is not None else _SERVICE_BY_TYPE[key]
        if arr is None or not arr.configured:
            return IndexerCheck(ok=True, service=service, message="not configured")  # the pipeline reports that
        try:
            working = await arr.working_indexer_names()
            if working:
                return IndexerCheck(ok=True, service=service, working=len(working))
            return await self._heal(arr, service, label)
        except ServiceError as e:
            log.warning("%s: indexer check failed (%s)", label or service, e.code)
            return IndexerCheck(ok=False, service=service, unreachable=True, message=f"{e.code}: {e.message}")
        except Exception as e:  # intake must never crash on the gate
            log.exception("%s: indexer check error", label or service)
            return IndexerCheck(ok=False, service=service, unreachable=True, message=type(e).__name__)

    async def _heal(self, arr: ArrClient, service: str, label: str) -> IndexerCheck:
        now = self.clock()
        last = await self.repo.kv_get(f"indexers:heal:{service}")
        if last and now - float(last) < HEAL_COOLDOWN_S:
            saved = await self._last_result(service)
            return IndexerCheck(ok=False, service=service, failing=saved["failing"], tested_at=saved["at"],
                                message="all indexers disabled; Test All on cooldown")
        await self.repo.kv_set(f"indexers:heal:{service}", str(now))  # set before the call: never hammer the *arr
        try:
            results = await arr.test_all_indexers()
        except ServiceError as e:  # Test All itself failed: the *arr is the problem, not the indexers
            return IndexerCheck(ok=False, service=service, heal_attempted=True, tested_at=now, unreachable=True,
                                message=f"test all: {e.code}: {e.message}")
        failing = [f"{name} — {error or 'failed'}" for name, ok, error in results if not ok]
        await self.repo.kv_set(f"indexers:last:{service}", json.dumps({"at": now, "failing": failing}))
        working = await arr.working_indexer_names()
        if working:
            log.info("%s: Test All re-enabled %d indexer(s) (%s)", label or service, len(working), service)
            return IndexerCheck(ok=True, service=service, working=len(working), healed=True, failing=failing,
                                heal_attempted=True, tested_at=now, message="healed by Test All")
        return IndexerCheck(ok=False, service=service, failing=failing, heal_attempted=True, tested_at=now,
                            message="all indexers still disabled after Test All")

    async def claim_alert(self, service: str) -> bool:
        """True when the owner may be alerted about `service` now (at most once per ALERT_COOLDOWN_S)."""
        now = self.clock()
        last = await self.repo.kv_get(f"indexers:alert:{service}")
        if last and now - float(last) < ALERT_COOLDOWN_S:
            return False
        await self.repo.kv_set(f"indexers:alert:{service}", str(now))
        return True

    async def _last_result(self, service: str) -> dict[str, Any]:
        raw = await self.repo.kv_get(f"indexers:last:{service}")
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {}
        failing = data.get("failing") if isinstance(data, dict) else None
        return {"at": float(data.get("at") or 0.0) if isinstance(data, dict) else 0.0,
                "failing": [str(x) for x in failing] if isinstance(failing, list) else []}


# --- owner-facing text (plain; no HTML) ----------------------------------------------------------

def down_alert_text(check: IndexerCheck) -> str:
    name = _NAME.get(check.service, check.service)
    if check.failing:
        shown = ", ".join(check.failing[:MAX_LISTED_FAILURES])
        if len(check.failing) > MAX_LISTED_FAILURES:
            shown += ", …"
        head = f"⚠️ {name}'s indexers are all down ({len(check.failing)} failing: {shown})."
    else:
        head = f"⚠️ {name} has no usable indexers."
    when = datetime.fromtimestamp(check.tested_at).strftime("%H:%M") if check.tested_at else "earlier"
    if check.heal_attempted:
        tested = f"Jellykeeperr re-tested them at {when} and they are still failing."
    else:
        tested = f"Jellykeeperr last re-tested them at {when}, and they were still failing."
    return (f"{head} {tested} Check Prowlarr → Indexers, then press Test All in {name} → Settings "
            f"→ Indexers. Requests are paused until they recover.")


def healed_alert_text(check: IndexerCheck, public_id: str) -> str:
    name = _NAME.get(check.service, check.service)
    return (f"ℹ️ {name}'s indexers were down; Jellykeeperr re-tested them and {check.working} "
            f"are back. Continuing with {public_id}.")


INDEXER_TASK = ("Sonarr/Radarr report all indexers down. Explain the likely cause from the failure messages "
                "(rate limiting, FlareSolverr, Prowlarr down, VPN) and give the owner 1–3 concrete steps.")


def indexer_summary_lines(info: Any, *, max_names: int = 12) -> list[str]:
    """Plain-text lines for a card or alert: which of the *arr's indexers work, which are down, and where the
    search results came from (results from indexers the *arr does not have cannot be grabbed)."""
    if not isinstance(info, dict):
        return []
    arr = str(info.get("arr") or "the *arr")
    working = [str(n) for n in info.get("working") or []]
    down = [str(n) for n in info.get("down") or []]

    def names(items: list[str]) -> str:
        return ", ".join(items[:max_names]) + (f" +{len(items) - max_names}" if len(items) > max_names else "")

    def counts(d: Any) -> str:
        pairs = sorted(((str(k), int(v)) for k, v in (d or {}).items()), key=lambda kv: (-kv[1], kv[0].lower()))
        return ", ".join(f"{k} {v}" for k, v in pairs[:max_names])
    total = len(working) + len(down)
    lines = [f"Indexers ({arr}): {len(working)} of {total} working" + (f": {names(working)}" if working else "")]
    if down:
        lines.append(f"Down: {names(down)}")
    used = counts(info.get("results"))
    unused = counts(info.get("unused"))
    if used:
        lines.append(f"Results from: {used}")
    if unused:
        lines.append(f"Not usable (indexer down or not in {arr}): {unused}")
    return lines
