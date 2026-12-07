"""Prometheus text exposition (format 0.0.4) for `GET /metrics`.

Each metric is one small async function returning its HELP/TYPE/sample lines. `render_prometheus`
runs them in order under a timeout; a metric that raises or times out is logged and omitted, and
the function never raises. Reads only (DB, HealthMonitor summary, /proc), no network.

To add a metric: write one `_metric_*` function and append it to `METRICS`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from ..models import Availability, EventDelivery, RequestState
from .types import DashboardContext
from .widgets import fetch_rows, process_rss_bytes, state_value

log = logging.getLogger(__name__)

METRIC_TIMEOUT_S = 3.0

MetricFn = Callable[[DashboardContext], Awaitable[list[str]]]


def _esc_label(value: str) -> str:
    """Label values: escape backslash, double quote and newline (exposition format 0.0.4)."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _esc_help(text: str) -> str:
    """HELP text: escape backslash and newline."""
    return text.replace("\\", "\\\\").replace("\n", "\\n")


def _fmt(value: float) -> str:
    if isinstance(value, bool):
        return str(int(value))
    f = float(value)
    return str(int(f)) if f.is_integer() else repr(f)


def _family(name: str, help_: str, mtype: str, samples: list[tuple[dict[str, str], float | int]]) -> list[str]:
    lines = [f"# HELP {name} {_esc_help(help_)}", f"# TYPE {name} {mtype}"]
    for labels, value in samples:
        label_str = ""
        if labels:
            label_str = "{" + ",".join(f'{k}="{_esc_label(v)}"' for k, v in labels.items()) + "}"
        lines.append(f"{name}{label_str} {_fmt(value)}")
    return lines


# --- metrics --------------------------------------------------------------------------------

async def _metric_up(ctx: DashboardContext) -> list[str]:
    return _family("jellybot_up", "1 while the Jellykeeperr process serves metrics.", "gauge", [({}, 1)])


async def _metric_availability(ctx: DashboardContext) -> list[str]:
    current = state_value(ctx.health.state)
    return _family("jellybot_availability", "Internal availability; 1 for the current state.", "gauge",
                   [({"state": a.value}, int(a.value == current)) for a in Availability])


async def _metric_requests(ctx: DashboardContext) -> list[str]:
    rows = await fetch_rows(ctx, "SELECT state, COUNT(*) AS n FROM requests GROUP BY state")
    counts = {r["state"]: int(r["n"]) for r in rows}
    return _family("jellybot_requests", "Requests currently in each state.", "gauge",
                   [({"state": s.value}, counts.get(s.value, 0)) for s in RequestState])


async def _metric_pending_approvals(ctx: DashboardContext) -> list[str]:
    pending = await ctx.repo.pending_approvals()
    return _family("jellybot_pending_approvals", "Approvals waiting for the owner's decision.", "gauge",
                   [({}, len(pending))])


async def _metric_service_up(ctx: DashboardContext) -> list[str]:
    comps = ctx.health.summary().get("components") or {}
    return _family("jellybot_service_up", "1 while the service's health check is OK (hysteresis applied).",
                   "gauge", [({"service": name}, int(bool(c.get("ok")))) for name, c in sorted(comps.items())])


async def _metric_events(ctx: DashboardContext) -> list[str]:
    rows = await fetch_rows(ctx, "SELECT delivery, COUNT(*) AS n FROM events GROUP BY delivery")
    counts = {r["delivery"]: int(r["n"]) for r in rows}
    return _family("jellybot_events", "Stored dispatcher events by delivery state.", "gauge",
                   [({"delivery": d.value}, counts.get(d.value, 0)) for d in EventDelivery])


async def _metric_outbox_backlog(ctx: DashboardContext) -> list[str]:
    rows = await fetch_rows(ctx, "SELECT COUNT(*) AS n FROM outbox WHERE sent_at IS NULL")
    return _family("jellybot_outbox_backlog", "Notifications not yet sent.", "gauge", [({}, int(rows[0]["n"]))])


async def _metric_rss(ctx: DashboardContext) -> list[str]:
    rss = process_rss_bytes()
    if rss is None:  # no /proc: omit the metric rather than export a fake value
        return []
    return _family("jellybot_process_resident_bytes", "Resident memory of the Jellykeeperr process.", "gauge",
                   [({}, rss)])


async def _metric_dry_run(ctx: DashboardContext) -> list[str]:
    return _family("jellybot_dry_run", "1 while dry-run mode is on (no grabs, no subtitle writes).", "gauge",
                   [({}, int(bool(ctx.settings.dry_run)))])


async def _metric_vpn(ctx: DashboardContext) -> list[str]:
    """Last on-demand VPN check. Omitted until the first check has run (never checked = no sample)."""
    monitor = ctx.clients.get("vpn_monitor")
    st = monitor.last if monitor is not None else None
    if st is None:
        return []
    return (_family("jellybot_vpn_ok", "1 while the last VPN check passed (tunnel connected, not on the home IP).",
                    "gauge", [({}, int(bool(st.ok)))])
            + _family("jellybot_vpn_last_check_timestamp_seconds", "Unix time of the last VPN check.", "gauge",
                      [({}, float(st.checked_at))]))


METRICS: tuple[tuple[str, MetricFn], ...] = (
    ("up", _metric_up),
    ("availability", _metric_availability),
    ("requests", _metric_requests),
    ("pending_approvals", _metric_pending_approvals),
    ("service_up", _metric_service_up),
    ("events", _metric_events),
    ("outbox_backlog", _metric_outbox_backlog),
    ("process_resident_bytes", _metric_rss),
    ("dry_run", _metric_dry_run),
    ("vpn", _metric_vpn),
)


async def render_prometheus(ctx: DashboardContext) -> str:
    """Exposition text for every metric in METRICS. Never raises; a failing metric is omitted."""
    out: list[str] = []
    for name, fn in METRICS:
        try:
            out.extend(await asyncio.wait_for(fn(ctx), timeout=METRIC_TIMEOUT_S))
        except Exception as e:  # noqa: BLE001
            log.warning("metric %s omitted: %s", name, type(e).__name__)
    return "\n".join(out) + "\n"


