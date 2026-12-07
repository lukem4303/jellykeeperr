"""Dashboard contracts shared by the onboarding, widgets and routes modules.

Frozen interface (see docs/DASHBOARD.md). Change only together with every consumer.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

StepStatus = Literal["locked", "todo", "waiting", "passed", "failed", "skipped"]
WidgetKind = Literal["stat", "health", "table", "list"]
WidgetSize = Literal["s", "m", "l"]


@dataclass(slots=True)
class Check:
    """One line in a step's test result. `detail`/`hint` must already be redacted."""

    name: str
    ok: bool
    detail: str = ""
    hint: str = ""  # what the owner should do when ok is False


@dataclass(slots=True)
class StepResult:
    status: StepStatus  # passed | failed | waiting (interactive step started, awaiting the owner)
    checks: list[Check] = field(default_factory=list)
    message: str = ""  # one-line summary for the UI
    at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class DashboardContext:
    """Everything the dashboard may read. Built once in wiring.py.

    `clients` keys: radarr, sonarr, prowlarr, qbittorrent, jellyfin, bazarr, opensubtitles
    (only configured ones present), plus vpn_monitor (always present; vpn.VpnMonitor). `health` is workers.health.HealthMonitor, `hermes` is
    dispatcher.hermes.HermesAdapter, `telegram` / `discord` are the bot objects (or None).
    `started_at` is process start time.
    """

    core: Any
    clients: dict[str, Any]
    health: Any
    hermes: Any
    telegram: Any
    discord: Any
    started_at: float = field(default_factory=time.time)

    @property
    def settings(self) -> Any:
        return self.core.s

    @property
    def repo(self) -> Any:
        return self.core.repo


@dataclass(frozen=True, slots=True)
class StepSpec:
    """One onboarding step.

    test(ctx)  -> runs the step's live checks (read-only, safe to repeat).
    start(ctx) -> optional: begins an interactive verification (sends a Telegram code, a Hermes ping,
                  a dry-run test request ...) and returns a `waiting` result; the next test() call
                  reports passed once the owner has completed the action.
    """

    id: str
    title: str
    description: str  # short markdown-free text shown above the step's checks
    instructions: tuple[str, ...]  # numbered owner instructions (plain text)
    required: bool
    test: Callable[[DashboardContext], Awaitable[StepResult]]
    start: Callable[[DashboardContext], Awaitable[StepResult]] | None = None
    start_label: str = ""  # button label for start(), e.g. "Send verification code"


@dataclass(slots=True)
class Widget:
    """A monitoring panel. The frontend renders by `kind`; adding a widget needs no frontend change.

    kind=stat   data={"value": str|number, "unit": str, "trend": str?, "status": ok|warn|bad|idle}
    kind=health data={"items": [{"name": str, "status": ok|warn|bad|idle, "detail": str}]}
    kind=table  data={"columns": [str], "rows": [[str|number]], "empty": str}
    kind=list   data={"items": [{"text": str, "meta": str, "status": ok|warn|bad|idle}], "empty": str}
    """

    id: str
    title: str
    kind: WidgetKind
    data: dict[str, Any]
    size: WidgetSize = "s"
    order: int = 100

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


WidgetProvider = Callable[[DashboardContext], Awaitable[list[Widget]]]
