"""Availability monitor: implements `core.AvailabilitySource`.

Every `settings.health_poll_interval_s` it checks, read-only:

* AI model   per `ai_provider`: LM Studio `/api/v1/models` (`loaded_instances`, fallback `/api/v0/models`), any
  OpenAI-compatible `/v1/models`, Anthropic `/v1/models/{id}`, Ollama `/api/tags` + `/api/ps`. "Loaded" only
  matters for local runtimes (LM Studio, Ollama) and only when `require_model_loaded` is True.
* Hermes     `GET hermes_health_url` -> 200 and `{"status": "ok"}`.
* Media services through injected async callables `name -> () -> bool` (the media/subtitle engineers'
  clients plug in via `add_media_check`).

Availability: OFFLINE if Hermes or the model is not OK, DEGRADED if the AI side is OK but a media service is
down, ONLINE otherwise (BUSY is reserved). Never calls inference or model-load endpoints.

Hysteresis: a component that was OK needs `FAIL_THRESHOLD` (2) consecutive failed checks before it counts as
down; one success recovers it. The initial state is OFFLINE until the first check completes.

Side effects (only once a `Core` is bound via `bind(core)`):

* a service that fails `settings.max_retries` consecutive checks emits one SERVICE_UNREACHABLE event
  (detail_key = service name) per down-episode and wakes the dispatcher;
* AI OFFLINE <-> ONLINE changes send a short owner alert (`core.owner.send_alert`). The last announced AI state
  is persisted in kv so restarts do not re-announce an unchanged state.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx

from ..config import Settings
from ..dispatcher.events import emit
from ..models import Availability, EventCode, Severity
from ..sanitize import redact, register_secret

if TYPE_CHECKING:  # pragma: no cover
    from ..core import Core

log = logging.getLogger(__name__)

MediaCheck = Callable[[], Awaitable[bool]]

FAIL_THRESHOLD = 2  # consecutive failures before an OK component counts as down
HERMES = "hermes"
LMSTUDIO = "lmstudio"
AI_COMPONENTS = (HERMES, LMSTUDIO)
KV_AI_STATE = "health:ai_state"


@dataclass(slots=True)
class CheckResult:
    ok: bool
    reachable: bool  # False -> the service itself did not answer properly (vs. "answered: model not loaded")
    detail: str = ""


@dataclass(slots=True)
class Component:
    name: str
    effective_ok: bool = False  # after hysteresis
    last_ok: bool | None = None
    reachable: bool | None = None
    consecutive_failures: int = 0
    unreachable_streak: int = 0
    unreachable_reported: bool = False
    unreachable_since: float | None = None
    detail: str = "not checked yet"
    last_ok_at: float | None = None
    checked_at: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def record(self, res: CheckResult, now: float) -> None:
        self.checked_at = now
        self.last_ok = res.ok
        self.reachable = res.reachable
        self.detail = redact(res.detail, limit=200)
        if res.ok:
            self.consecutive_failures = 0
            self.effective_ok = True
            self.last_ok_at = now
        else:
            self.consecutive_failures += 1
            if not self.effective_ok or self.consecutive_failures >= FAIL_THRESHOLD:
                self.effective_ok = False
        if res.reachable:
            self.unreachable_streak = 0
            self.unreachable_reported = False
            self.unreachable_since = None
        else:
            if self.unreachable_streak == 0:
                self.unreachable_since = now
            self.unreachable_streak += 1

    def public(self) -> dict[str, Any]:
        return {
            "ok": self.effective_ok,
            "last_check_ok": self.last_ok,
            "reachable": self.reachable,
            "consecutive_failures": self.consecutive_failures,
            "detail": self.detail,
            "last_ok_at": self.last_ok_at,
            "checked_at": self.checked_at,
        }


class HealthMonitor:
    """`HealthMonitor(settings, media_checks=None, transport=None)`; `bind(core)` after Core is built."""

    def __init__(self, settings: Settings, *, media_checks: dict[str, MediaCheck] | None = None,
                 transport: httpx.AsyncBaseTransport | None = None, clock: Callable[[], float] = time.time):
        self.s = settings
        self._clock = clock
        self._media: dict[str, MediaCheck] = dict(media_checks or {})
        self._components: dict[str, Component] = {n: Component(n) for n in AI_COMPONENTS}
        for n in self._media:
            self._components[n] = Component(n)
        self._state = Availability.OFFLINE
        self._checked_once = False
        self._lock = asyncio.Lock()
        self.core: Core | None = None
        register_secret(settings.lmstudio_api_token.get_secret_value())
        register_secret(settings.ai_api_key.get_secret_value())
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(min(settings.http_timeout_s, 10.0)),
                                         transport=transport, follow_redirects=False)

    # --- wiring ---------------------------------------------------------------------
    def bind(self, core: Core) -> None:
        self.core = core

    def add_media_check(self, name: str, check: MediaCheck) -> None:
        if name in AI_COMPONENTS:
            raise ValueError(f"reserved component name: {name}")
        self._media[name] = check
        self._components.setdefault(name, Component(name))

    async def aclose(self) -> None:
        await self._client.aclose()

    # --- AvailabilitySource -----------------------------------------------------------
    @property
    def state(self) -> Availability:
        return self._state

    def summary(self) -> dict:
        return {
            "availability": self._state.value,
            "public": self._state.public,
            "accepts_new_requests": self._state.accepts_new_requests,
            "model": self.s.ai_model_id,
            "ai_provider": self.s.ai_kind or "none",
            "require_model_loaded": self.s.require_model_loaded,
            "checked": self._checked_once,
            "components": {n: c.public() for n, c in self._components.items()},
        }

    # --- loop -------------------------------------------------------------------------
    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.check_once()
            except Exception:  # never let the monitor die
                log.exception("health check failed")
            try:
                await asyncio.wait_for(stop.wait(), timeout=max(1, self.s.health_poll_interval_s))
            except TimeoutError:
                pass

    async def check_once(self) -> Availability:
        async with self._lock:
            names = [HERMES, LMSTUDIO, *self._media]
            results = await asyncio.gather(
                self._check_hermes(), self._check_lmstudio(), *(self._check_media(n) for n in self._media),
            )
            now = self._clock()
            for name, res in zip(names, results, strict=True):
                self._components[name].record(res, now)
            prev, prev_checked = self._state, self._checked_once
            self._state = self._compute()
            self._checked_once = True
            if prev is not self._state or not prev_checked:
                log.info("availability %s -> %s", prev.value, self._state.value)
            await self._side_effects(prev)
            return self._state

    def _compute(self) -> Availability:
        if not all(self._components[n].effective_ok for n in AI_COMPONENTS):
            return Availability.OFFLINE
        if any(not self._components[n].effective_ok for n in self._media):
            return Availability.DEGRADED
        return Availability.ONLINE

    # --- checks -----------------------------------------------------------------------
    async def _check_hermes(self) -> CheckResult:
        if not self.s.hermes_health_url.strip():
            return CheckResult(True, True, "disabled (not configured)")
        try:
            r = await self._client.get(self.s.hermes_health_url)
        except httpx.HTTPError as e:
            return CheckResult(False, False, f"unreachable: {type(e).__name__}")
        if r.status_code != 200:
            return CheckResult(False, False, f"http {r.status_code}")
        try:
            ok = r.json().get("status") == "ok"
        except (ValueError, AttributeError):
            return CheckResult(False, False, "bad response")
        return CheckResult(ok, True, "ok" if ok else "status not ok")

    async def _check_lmstudio(self) -> CheckResult:
        """AI model availability for the configured provider (component name kept as "lmstudio")."""
        if not self.s.lmstudio_enabled:
            return CheckResult(True, True, "disabled (not configured)")
        kind = self.s.ai_kind
        checks = {"lmstudio": self._probe_lmstudio, "openai": self._probe_openai,
                  "anthropic": self._probe_anthropic, "ollama": self._probe_ollama}
        probe = checks.get(kind)
        if probe is None:
            return CheckResult(False, True, f"unknown AI provider {kind!r} (use {', '.join(checks)})")
        return await probe(self.s.ai_base_url, self.s.ai_model_id, self.s.ai_secret)

    async def _probe_openai(self, base: str, model: str, key: str) -> CheckResult:
        """OpenAI-compatible APIs: GET {base}/models lists data[].id (no loaded/unloaded notion)."""
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        url = f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models"
        try:
            r = await self._client.get(url, headers=headers)
            if r.status_code in (401, 403):
                return CheckResult(False, True, f"http {r.status_code} (check the API key)")
            if r.status_code != 200:
                return CheckResult(False, False, f"http {r.status_code}")
            ids = {m.get("id") for m in r.json().get("data", []) if isinstance(m, dict)}
        except (httpx.HTTPError, ValueError, AttributeError) as e:
            return CheckResult(False, False, type(e).__name__)
        return CheckResult(True, True, "model available") if model in ids else CheckResult(
            False, True, "model not present")

    async def _probe_anthropic(self, base: str, model: str, key: str) -> CheckResult:
        """Anthropic Models API: GET /v1/models/{id} -> 200 when the model exists, 404 when it does not."""
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        try:
            r = await self._client.get(f"{base}/v1/models/{model}", headers=headers)
        except httpx.HTTPError as e:
            return CheckResult(False, False, type(e).__name__)
        if r.status_code == 200:
            return CheckResult(True, True, "model available")
        if r.status_code == 404:
            return CheckResult(False, True, "model not present")
        if r.status_code in (401, 403):
            return CheckResult(False, True, f"http {r.status_code} (check the API key)")
        return CheckResult(False, False, f"http {r.status_code}")

    async def _probe_ollama(self, base: str, model: str, key: str) -> CheckResult:
        """Ollama: /api/tags lists installed models, /api/ps the loaded ones."""
        headers = {"Authorization": f"Bearer {key}"} if key else {}

        def names(payload: dict) -> set[str]:
            out: set[str] = set()
            for m in payload.get("models", []):
                if isinstance(m, dict):
                    for k in ("name", "model"):
                        v = str(m.get(k) or "")
                        out |= {v, v.removesuffix(":latest")}
            return out
        try:
            r = await self._client.get(f"{base}/api/tags", headers=headers)
            if r.status_code != 200:
                return CheckResult(False, False, f"http {r.status_code}")
            if model not in names(r.json()):
                return CheckResult(False, True, "model not present")
            r = await self._client.get(f"{base}/api/ps", headers=headers)
            loaded = r.status_code == 200 and model in names(r.json())
        except (httpx.HTTPError, ValueError, AttributeError) as e:
            return CheckResult(False, False, type(e).__name__)
        return self._model_result(present=True, loaded=loaded)

    async def _probe_lmstudio(self, base: str, model: str, key: str) -> CheckResult:
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        v1_err = ""
        try:
            r = await self._client.get(f"{base}/api/v1/models", headers=headers)
            if r.status_code == 200:
                models = r.json().get("models")
                if isinstance(models, list):
                    for m in models:
                        if isinstance(m, dict) and m.get("key") == model:
                            loaded = bool(m.get("loaded_instances"))
                            return self._model_result(present=True, loaded=loaded)
                    return CheckResult(False, True, "model not present")
                v1_err = "bad v1 response"
            else:
                v1_err = f"v1 http {r.status_code}"
        except (httpx.HTTPError, ValueError, AttributeError) as e:
            v1_err = f"v1 {type(e).__name__}"
        # Fallback: v0 REST API (data[]{id,state})
        try:
            r = await self._client.get(f"{base}/api/v0/models", headers=headers)
            if r.status_code != 200:
                return CheckResult(False, False, f"{v1_err}; v0 http {r.status_code}")
            data = r.json().get("data")
            if not isinstance(data, list):
                return CheckResult(False, False, f"{v1_err}; bad v0 response")
            for m in data:
                if isinstance(m, dict) and m.get("id") == model:
                    return self._model_result(present=True, loaded=m.get("state") == "loaded")
            return CheckResult(False, True, "model not present")
        except (httpx.HTTPError, ValueError, AttributeError) as e:
            return CheckResult(False, False, f"{v1_err}; v0 {type(e).__name__}")

    def _model_result(self, *, present: bool, loaded: bool) -> CheckResult:
        if loaded:
            return CheckResult(True, True, "model loaded")
        if present and not self.s.require_model_loaded:
            return CheckResult(True, True, "model present (not loaded; loading not required)")
        return CheckResult(False, True, "model not loaded")

    async def _check_media(self, name: str) -> CheckResult:
        try:
            ok = bool(await asyncio.wait_for(self._media[name](), timeout=self.s.http_timeout_s + 5))
        except Exception as e:  # noqa: BLE001 - any media client failure means "down", never a crash
            return CheckResult(False, False, f"error: {type(e).__name__}")
        return CheckResult(ok, ok, "ok" if ok else "health check failed")

    # --- side effects -----------------------------------------------------------------
    async def _side_effects(self, prev: Availability) -> None:
        core = self.core
        if core is None:
            return
        await self._report_outages(core)
        ai_now = "offline" if self._state is Availability.OFFLINE else "online"
        try:
            ai_prev = await core.repo.kv_get(KV_AI_STATE)
            if ai_prev == ai_now:
                return
            await core.repo.kv_set(KV_AI_STATE, ai_now)
        except Exception:
            log.exception("health kv access failed")
            return
        if ai_now == "online":
            core.wake.dispatch.set()  # retry events that fell back while Hermes was down
        if ai_prev is None or core.owner is None or self._ai_quiet:
            return  # first ever check: record silently; AI changes are not alerted unless they matter
        try:
            await core.owner.send_alert(self._ai_alert_text(ai_now))
        except Exception:
            log.exception("failed to send availability alert")

    @property
    def _ai_quiet(self) -> bool:
        """AI model up/down is not worth a Telegram message unless requests depend on it or the owner opted in."""
        return not (self.s.ai_required_for_requests or self.s.ai_alerts)

    async def _report_outages(self, core: Core) -> None:
        """One SERVICE_UNREACHABLE per outage episode, after `outage_grace_s`, grouping everything down at once."""
        now = self._clock()
        streak = max(1, self.s.max_retries)

        def reportable(c: Component) -> bool:
            return (c.unreachable_streak > 0 and not c.unreachable_reported
                    and not (c.name == LMSTUDIO and self._ai_quiet))
        due = [c for c in self._components.values() if reportable(c) and c.unreachable_streak >= streak
               and now - (c.unreachable_since or now) >= self.s.outage_grace_s]
        if not due:
            return
        group = sorted((c for c in self._components.values() if reportable(c)), key=lambda c: c.name)
        for c in group:
            c.unreachable_reported = True
        names = [c.name for c in group]
        many = len(group) > 1
        try:
            eid = await emit(
                core.repo, code=EventCode.SERVICE_UNREACHABLE, severity=Severity.ERROR, request=None,
                diagnostics={"service": ", ".join(names), "services": {
                    c.name: {"consecutive_failures": c.unreachable_streak, "last_error": c.detail,
                             "down_for_s": int(now - (c.unreachable_since or now)), "last_ok_at": c.last_ok_at}
                    for c in group}, "availability": self._state.value},
                task=("Several services went unreachable together, which usually means their host or Docker stack "
                      "restarted; say what to check if they do not come back. " if many else
                      f"Explain likely causes of the '{names[0]}' service being unreachable and what the owner "
                      "should check. ") + "Requests already approved keep being monitored.",
                cooldown_s=self.s.event_cooldown_s, detail_key="+".join(names),
                error_code="unreachable", error_message="; ".join(f"{c.name}: {c.detail}" for c in group)[:500],
            )
            if eid:
                core.wake.dispatch.set()
        except Exception:
            log.exception("failed to emit SERVICE_UNREACHABLE for %s", names)

    def _ai_alert_text(self, ai_now: str) -> str:
        h, m = self._components[HERMES], self._components[LMSTUDIO]
        blocking = self.s.ai_required_for_requests
        if ai_now == "offline":
            effect = ("new requests are blocked" if blocking
                      else "requests still work; problems come to you as plain alerts")
            return (f"Jellykeeperr AI is OFFLINE - {effect}. Hermes: {h.detail}. "
                    f"Model {self.s.lmstudio_model_id}: {m.detail}. Approved requests keep running.")
        return ("Jellykeeperr AI is back ONLINE - new requests are accepted again." if blocking
                else "Jellykeeperr AI is back ONLINE - Hermes handles problem reports again.")
