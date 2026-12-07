"""Owner dashboard monitoring widgets: the data layer behind `GET /ui/api/dashboard`.

How it works
------------
`PROVIDERS` is an ordered list of async *providers*. A provider takes the `DashboardContext`
and returns a list of `Widget`s (the frozen shapes per `kind` are in dashboard/types.py).
`collect_widgets()` runs every provider concurrently, each under a `PROVIDER_TIMEOUT_S`
timeout, and sorts the result by `order`. A provider that raises or times out is replaced by
one "unavailable" list widget, so one broken panel never breaks the page.

Rules for providers (they keep the page stable and the data safe):

* read only: Repo methods, or parameterized and LIMITed SELECTs on `ctx.repo.conn`;
* no network: only the DB, the HealthMonitor's cached `summary()`, /proc, /sys and settings;
* never expose requester ids, release guids or titles, download ids, indexer names, URLs or
  error messages; every free text goes through `sanitize.redact`;
* a missing /proc or /sys value is shown as "n/a", never raised.

How to add a widget (the "scale up" path)
-----------------------------------------
1. Write one provider with the decorator (id, title and order live on the decorator and are
   used for the "unavailable" fallback):

       @widget_provider("queued", "Queued", order=65)
       async def queued(ctx: DashboardContext) -> list[Widget]:
           rows = await fetch_rows(ctx, "SELECT COUNT(*) AS n FROM requests WHERE state=?", ("queued",))
           return [Widget(id="queued", title="Queued", kind="stat", size="s", order=65,
                          data={"value": rows[0]["n"], "unit": "requests", "status": "idle"})]

2. Append it to `PROVIDERS` at the bottom of this file.
3. Add a test in tests/test_dashboard_widgets.py.

The frontend needs no change for a new stat, health, table or list widget.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from .. import __version__
from ..db import ACTIVE_STATES
from ..models import TERMINAL_STATES, RequestState
from ..sanitize import redact
from ..state_machine import PUBLIC_LABEL
from ..vpn import CONNECTED, mask_ip
from .types import DashboardContext, Widget, WidgetProvider

log = logging.getLogger(__name__)

PROVIDER_TIMEOUT_S = 3.0
PROC_STATUS = "/proc/self/status"
CGROUP_MEMORY_MAX = "/sys/fs/cgroup/memory.max"
NA = "n/a"
TABLE_MAX_ROWS = 50
RECENT_MAX_ITEMS = 10
APPROVAL_WARN_AGE_S = 3600  # a pending approval older than this is shown as a warning

TERMINAL_VALUES: tuple[str, ...] = tuple(sorted(s.value for s in TERMINAL_STATES))
AVAILABILITY_STATUS = {"online": "ok", "busy": "warn", "degraded": "warn", "offline": "bad"}
TERMINAL_STATUS = {"available": "ok", "failed": "bad", "rejected": "warn", "cancelled": "idle"}
SEVERITY_STATUS = {"critical": "bad", "error": "bad", "warning": "warn", "info": "idle"}

# (health component name, label). Names match the clients' add_media_check names.
SERVICES: tuple[tuple[str, str], ...] = (
    ("lmstudio", "LM Studio model"),
    ("hermes", "Hermes"),
    ("radarr", "Radarr"),
    ("sonarr", "Sonarr"),
    ("prowlarr", "Prowlarr"),
    ("qbittorrent", "qBittorrent"),
    ("jellyfin", "Jellyfin"),
    ("bazarr", "Bazarr"),
    ("opensubtitles", "OpenSubtitles"),
)

# --- helpers (also used by metrics.py) -------------------------------------------------

_last_state: tuple[str, float] | None = None


def state_value(state: Any) -> str:
    """Availability enum (or plain string) -> its string value."""
    return str(getattr(state, "value", state))


def state_since(state: str, now: float) -> float:
    """Time the availability state was first observed by this process (reset on change)."""
    global _last_state
    if _last_state is None or _last_state[0] != state:
        _last_state = (state, now)
    return _last_state[1]


def label_for(state: str) -> str:
    try:
        return PUBLIC_LABEL[RequestState(state)]
    except (ValueError, KeyError):
        return state


def clip(text: Any, limit: int = 120) -> str:
    return redact("" if text is None else str(text), limit=limit)


def title_of(row: dict[str, Any]) -> str:
    return clip(row.get("canonical_title") or row.get("title"))


def duration(seconds: Any) -> str:
    """Seconds -> '42s', '5m 07s', '1h 05m', '2d 03h'."""
    if seconds is None:
        return NA
    try:
        s = max(0, int(float(seconds)))
    except (TypeError, ValueError):
        return NA
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m {s:02d}s"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h {m:02d}m"
    d, h = divmod(h, 24)
    return f"{d}d {h:02d}h"


def ago(ts: Any, now: float) -> str:
    if ts is None:
        return NA
    try:
        return f"{duration(max(0.0, now - float(ts)))} ago"
    except (TypeError, ValueError):
        return NA


def bytes_human(n: int | None) -> str:
    if n is None:
        return NA
    units = ("B", "KB", "MB", "GB", "TB")
    x, i = float(n), 0
    while x >= 1024 and i < len(units) - 1:
        x /= 1024
        i += 1
    return f"{x:.0f} {units[i]}" if (i == 0 or x >= 10) else f"{x:.1f} {units[i]}"


def percent(progress: Any) -> int | str:
    """Repo stores progress as a 0..1 fraction; the dashboard shows an integer percent."""
    if progress is None:
        return NA
    try:
        return round(min(max(float(progress), 0.0), 1.0) * 100)
    except (TypeError, ValueError):
        return NA


def process_rss_bytes() -> int | None:
    """VmRSS from /proc/self/status (kB) -> bytes; None when unavailable."""
    try:
        with open(PROC_STATUS, encoding="ascii", errors="replace") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except Exception:  # noqa: BLE001 - /proc missing or odd: degrade, never raise
        return None
    return None


def memory_limit_text() -> str:
    """cgroup v2 memory.max -> 'unlimited' or a size; 'n/a' when the file is missing."""
    try:
        raw = Path(CGROUP_MEMORY_MAX).read_text(encoding="ascii").strip()
    except Exception:  # noqa: BLE001
        return NA
    if raw == "max":
        return "unlimited"
    try:
        return bytes_human(int(raw))
    except ValueError:
        return NA


def db_file_size(path: str) -> int | None:
    try:
        return os.path.getsize(path)
    except OSError:
        return None


async def fetch_rows(ctx: DashboardContext, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
    """Read-only query on the shared connection. Callers pass parameterized, LIMITed SQL only."""
    cur = await ctx.repo.conn.execute(sql, tuple(params))
    return [dict(r) for r in await cur.fetchall()]


def _placeholders(values: Sequence[Any]) -> str:
    return ",".join("?" * len(values))


# --- provider registration ----------------------------------------------------------------

def widget_provider(widget_id: str, title: str, *, order: int = 100) -> Callable[[WidgetProvider], WidgetProvider]:
    """Decorator: records the widget id/title/order used for the 'unavailable' fallback."""

    def deco(fn: WidgetProvider) -> WidgetProvider:
        fn.widget_id = widget_id  # type: ignore[attr-defined]
        fn.widget_title = title  # type: ignore[attr-defined]
        fn.widget_order = order  # type: ignore[attr-defined]
        return fn

    return deco


def _meta(provider: WidgetProvider) -> tuple[str, str, int]:
    return (
        getattr(provider, "widget_id", getattr(provider, "__name__", "unknown")),
        getattr(provider, "widget_title", "Unknown"),
        getattr(provider, "widget_order", 100),
    )


def _unavailable(provider: WidgetProvider) -> Widget:
    wid, title, order = _meta(provider)
    return Widget(id=wid, title=title, kind="list", size="m", order=order,
                  data={"items": [{"text": "unavailable", "status": "bad"}]})


# --- providers ------------------------------------------------------------------------------

@widget_provider("availability", "Availability", order=10)
async def availability(ctx: DashboardContext) -> list[Widget]:
    summary = ctx.health.summary()
    if not summary.get("checked"):
        return [Widget(id="availability", title="Availability", kind="stat", size="s", order=10,
                       data={"value": "checking", "unit": "", "status": "idle"})]
    state = state_value(ctx.health.state)
    now = time.time()
    since = state_since(state, now)
    return [Widget(id="availability", title="Availability", kind="stat", size="s", order=10,
                   data={"value": state, "unit": "",
                         "trend": f"since {time.strftime('%H:%M', time.localtime(since))} ({duration(now - since)})",
                         "status": AVAILABILITY_STATUS.get(state, "idle")})]


@widget_provider("mode", "Mode", order=20)
async def mode(ctx: DashboardContext) -> list[Widget]:
    dry = bool(ctx.settings.dry_run)
    return [Widget(id="mode", title="Mode", kind="stat", size="s", order=20,
                   data={"value": "DRY RUN" if dry else "LIVE", "unit": "",
                         "status": "warn" if dry else "ok"})]


@widget_provider("active_requests", "Active requests", order=30)
async def active_requests(ctx: DashboardContext) -> list[Widget]:
    rows = await fetch_rows(
        ctx, f"SELECT COUNT(*) AS n FROM requests WHERE state IN ({_placeholders(ACTIVE_STATES)})", ACTIVE_STATES)
    n = int(rows[0]["n"])
    return [Widget(id="active_requests", title="Active requests", kind="stat", size="s", order=30,
                   data={"value": n, "unit": "non-terminal", "status": "ok" if n else "idle"})]


@widget_provider("pending_approvals", "Pending approvals", order=40)
async def pending_approvals(ctx: DashboardContext) -> list[Widget]:
    pending = await ctx.repo.pending_approvals()
    now = time.time()
    data: dict[str, Any] = {"value": len(pending), "unit": "pending", "status": "idle"}
    oldest = min((float(a["created_at"]) for a in pending), default=None)
    if oldest is not None:
        age = now - oldest
        data["trend"] = f"oldest {duration(age)}"
        data["status"] = "warn" if age > APPROVAL_WARN_AGE_S else "ok"
    return [Widget(id="pending_approvals", title="Pending approvals", kind="stat", size="s", order=40, data=data)]


def _service_item(label: str, comp: dict[str, Any] | None, prefix: str = "") -> dict[str, str]:
    if not comp:
        return {"name": label, "status": "idle", "detail": "not configured"}
    if comp.get("checked_at") is None:
        return {"name": label, "status": "idle", "detail": "not checked yet"}
    detail = clip(comp.get("detail"), 160)
    if prefix:
        detail = f"{prefix}: {detail}" if detail else prefix
    if not comp.get("ok"):
        status = "bad"
    elif comp.get("last_check_ok") is False:  # still OK by hysteresis, but the last check failed
        status = "warn"
    else:
        status = "ok"
    return {"name": label, "status": status, "detail": detail}


def _vpn_items(ctx: DashboardContext, monitor: Any, comps: dict[str, Any]) -> list[dict[str, str]]:
    """Shows the LAST on-demand result (no network). Prowlarr shares qBittorrent's gluetun network."""
    configured = monitor is not None and bool(monitor.configured)
    st = monitor.last if configured else None
    if st is None:
        first = ("Not checked yet, runs before each download" if configured else "not configured")
        idle = "not checked yet" if configured else "not configured"
        items = [{"name": "Last check", "status": "idle", "detail": first},
                 {"name": "VPN tunnel", "status": "idle", "detail": idle},
                 {"name": "Home IP not exposed", "status": "idle", "detail": idle},
                 {"name": "qBittorrent", "status": "idle", "detail": idle}]
        prowlarr_vpn = idle
    else:
        when = ago(st.checked_at, time.time())
        label = f", before {clip(monitor.last_label, 40)}" if monitor.last_label else ""
        items = [{"name": "Last check", "status": "ok" if st.ok else "bad",
                  "detail": f"{'passed' if st.ok else 'failed'} {when}{label}"}]
        tunnel_up = st.connection_status == CONNECTED and st.vpn_ip is not None
        items.append({"name": "VPN tunnel", "status": "ok" if tunnel_up else "bad",
                      "detail": f"{clip(st.connection_status or 'status unknown', 40)}; exit {mask_ip(st.vpn_ip)}"})
        if st.home_ip is None:
            items.append({"name": "Home IP not exposed", "status": "idle", "detail": "home IP unknown"})
        elif st.vpn_ip is None:
            items.append({"name": "Home IP not exposed", "status": "idle", "detail": "tunnel IP unknown"})
        elif st.vpn_ip == st.home_ip:
            items.append({"name": "Home IP not exposed", "status": "bad",
                          "detail": f"home {mask_ip(st.home_ip)} equals the tunnel IP"})
        else:
            items.append({"name": "Home IP not exposed", "status": "ok",
                          "detail": f"home {mask_ip(st.home_ip)}; tunnel IP {mask_ip(st.vpn_ip)}"})
        if st.connection_status is not None and st.vpn_ip is not None:
            items.append({"name": "qBittorrent", "status": "ok",
                          "detail": f"reachable; tracker IP {mask_ip(st.vpn_ip)}"})
        else:
            items.append({"name": "qBittorrent", "status": "bad",
                          "detail": clip("; ".join(st.reasons) or "not reachable", 160)})
        prowlarr_vpn = "VPN check failing" if not st.ok else ""
    prow = comps.get("prowlarr")
    if prow is None or not prow.get("ok"):
        items.append(_service_item("Prowlarr", prow))
    elif st is None:
        items.append({"name": "Prowlarr", "status": "idle", "detail": prowlarr_vpn})
    elif st.ok:
        items.append({"name": "Prowlarr", "status": "ok", "detail": "same VPN network as qBittorrent"})
    else:
        items.append({"name": "Prowlarr", "status": "bad",
                      "detail": f"same VPN network as qBittorrent; {prowlarr_vpn}"})
    return items


@widget_provider("vpn", "VPN protection", order=45)
async def vpn(ctx: DashboardContext) -> list[Widget]:
    monitor = ctx.clients.get("vpn_monitor")
    comps = ctx.health.summary().get("components") or {}
    return [Widget(id="vpn", title="VPN protection", kind="health", size="m", order=45,
                   data={"items": _vpn_items(ctx, monitor, comps)})]


@widget_provider("services", "Services", order=50)
async def services(ctx: DashboardContext) -> list[Widget]:
    summary = ctx.health.summary()
    comps = summary.get("components") or {}
    model = clip(summary.get("model"), 80)
    known = {key for key, _ in SERVICES}
    items = [_service_item(label, comps.get(key), model if key == "lmstudio" else "") for key, label in SERVICES]
    items += [_service_item(clip(name, 40), comp) for name, comp in comps.items() if name not in known]
    return [Widget(id="services", title="Services", kind="health", size="m", order=50, data={"items": items})]


@widget_provider("requests", "Requests", order=60)
async def requests(ctx: DashboardContext) -> list[Widget]:
    rows = await fetch_rows(
        ctx,
        "SELECT public_id, title, canonical_title, state, progress, eta_seconds FROM requests "
        f"WHERE state IN ({_placeholders(ACTIVE_STATES)}) ORDER BY updated_at DESC, id DESC LIMIT ?",
        (*ACTIVE_STATES, TABLE_MAX_ROWS),
    )
    table = [
        [clip(r["public_id"], 16), title_of(r), label_for(r["state"]), percent(r["progress"]),
         duration(r["eta_seconds"])]
        for r in rows
    ]
    return [Widget(id="requests", title="Requests", kind="table", size="l", order=60,
                   data={"columns": ["ID", "Title", "State", "Progress %", "ETA"], "rows": table,
                         "empty": "No active requests"})]


@widget_provider("recent", "Recent outcomes", order=70)
async def recent(ctx: DashboardContext) -> list[Widget]:
    now = time.time()
    rows = await fetch_rows(
        ctx,
        "SELECT public_id, title, canonical_title, state, error_code, updated_at FROM requests "
        f"WHERE state IN ({_placeholders(TERMINAL_VALUES)}) ORDER BY updated_at DESC, id DESC LIMIT ?",
        (*TERMINAL_VALUES, RECENT_MAX_ITEMS),
    )
    items = []
    for r in rows:
        meta = [clip(r["public_id"], 16), label_for(r["state"])]
        if r["state"] == RequestState.FAILED.value and r["error_code"]:
            meta.append(clip(r["error_code"], 40))
        meta.append(ago(r["updated_at"], now))
        items.append({"text": title_of(r), "meta": " - ".join(meta),
                      "status": TERMINAL_STATUS.get(r["state"], "idle")})
    return [Widget(id="recent", title="Recent outcomes", kind="list", size="m", order=70,
                   data={"items": items, "empty": "No finished requests yet"})]


@widget_provider("events", "Recent events", order=80)
async def events(ctx: DashboardContext) -> list[Widget]:
    now = time.time()
    rows = await fetch_rows(
        ctx,
        "SELECT e.code, e.severity, e.delivery, e.created_at, r.public_id FROM events e "
        "LEFT JOIN requests r ON r.id = e.request_id ORDER BY e.id DESC LIMIT ?",
        (RECENT_MAX_ITEMS,),
    )
    items = []
    for r in rows:
        status = "bad" if r["delivery"] == "failed" else SEVERITY_STATUS.get(r["severity"], "idle")
        meta = [clip(r["public_id"] or "no request", 16), clip(r["delivery"], 20), ago(r["created_at"], now)]
        items.append({"text": clip(r["code"], 60), "meta": " - ".join(meta), "status": status})
    return [Widget(id="events", title="Recent events", kind="list", size="m", order=80,
                   data={"items": items, "empty": "No events yet"})]


@widget_provider("system", "System", order=90)
async def system(ctx: DashboardContext) -> list[Widget]:
    try:
        backlog: Any = (await fetch_rows(ctx, "SELECT COUNT(*) AS n FROM outbox WHERE sent_at IS NULL"))[0]["n"]
    except Exception:  # noqa: BLE001
        backlog = NA
    rows = [
        ["Uptime", duration(time.time() - float(ctx.started_at))],
        ["Process RSS", bytes_human(process_rss_bytes())],
        ["Memory limit", memory_limit_text()],
        ["DB size", bytes_human(db_file_size(ctx.settings.db_path))],
        ["Outbox backlog", backlog],
        ["Version", __version__],
    ]
    return [Widget(id="system", title="System", kind="table", size="m", order=90,
                   data={"columns": ["Item", "Value"], "rows": rows, "empty": "No system data"})]


PROVIDERS: list[WidgetProvider] = [
    availability,
    mode,
    active_requests,
    pending_approvals,
    vpn,
    services,
    requests,
    recent,
    events,
    system,
]


# --- collection -----------------------------------------------------------------------------

async def _run_provider(provider: WidgetProvider, ctx: DashboardContext) -> list[Widget]:
    try:
        return list(await asyncio.wait_for(provider(ctx), timeout=PROVIDER_TIMEOUT_S))
    except Exception as e:  # noqa: BLE001 - includes TimeoutError; never break the page
        wid, _, _ = _meta(provider)
        log.warning("dashboard widget %s unavailable: %s", wid, type(e).__name__)
        return [_unavailable(provider)]


async def collect_widgets(ctx: DashboardContext) -> list[Widget]:
    """Run every provider in PROVIDERS concurrently; return all widgets sorted by `order`."""
    groups = await asyncio.gather(*(_run_provider(p, ctx) for p in PROVIDERS))
    widgets = [w for group in groups for w in group]
    widgets.sort(key=lambda w: w.order)
    return widgets
