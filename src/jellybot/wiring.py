"""Assemble clients, workers, bots and the API into one supervised process.

Only configured services are constructed. Every long-running piece is exposed
as a named loop so `__main__.supervise` can restart it independently.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import uvicorn

from .config import Settings
from .core import Core
from .dashboard.types import DashboardContext
from .db import Repo

log = logging.getLogger(__name__)

Loop = Callable[[], Awaitable[None]]


@dataclass
class App:
    core: Core
    loops: dict[str, Loop] = field(default_factory=dict)
    _starters: list[Callable[[], Awaitable[None]]] = field(default_factory=list)
    _closers: list[Callable[[], Awaitable[None]]] = field(default_factory=list)
    _background: list[asyncio.Task] = field(default_factory=list)

    async def start(self) -> None:
        for fn in self._starters:
            await fn()

    async def close(self) -> None:
        for t in self._background:
            t.cancel()
        for fn in reversed(self._closers):
            with contextlib.suppress(Exception):
                await fn()


async def _start_with_retry(name: str, bot: Any, stop: asyncio.Event, *, first_delay_s: float = 5.0,
                            max_delay_s: float = 300.0) -> None:
    """Start `bot` (an object with async start()/stop()), retrying with exponential backoff until it works or
    `stop` is set. Never raises."""
    delay = first_delay_s
    while not stop.is_set():
        try:
            await bot.start()
            return
        except Exception as e:  # noqa: BLE001 - any start failure is retried, never fatal
            log.warning("%s start failed (%s); retrying in %.0f s", name, type(e).__name__, delay)
            with contextlib.suppress(Exception):
                await bot.stop()
        try:
            await asyncio.wait_for(stop.wait(), timeout=delay)
        except TimeoutError:
            pass
        delay = min(delay * 2, max_delay_s)


def _health_check(client: Any) -> Callable[[], Awaitable[bool]]:
    async def check() -> bool:
        try:
            res = await client.health()
        except Exception:  # noqa: BLE001 - health checks never raise into the monitor
            return False
        return bool(res.get("ok")) if isinstance(res, dict) else bool(res)

    return check


def _status_check(client: Any, path: str) -> Callable[[], Awaitable[bool]]:
    """Health for a client without a health() method: one read-only GET, any failure = down."""

    async def check() -> bool:
        try:
            await client.get(path)
        except Exception:  # noqa: BLE001 - health checks never raise into the monitor
            return False
        return True

    return check


def _title_search(radarr: Any, sonarr: Any) -> Callable[[str], Awaitable[list[tuple[str, str]]]]:
    """Discord autocomplete: cheap lookups through the *arr metadata proxy (no extra API key)."""

    async def search(q: str) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for client, kind in ((radarr, "movie"), (sonarr, "tv")):
            if client is None or not client.configured:
                continue
            try:
                for item in (await client.lookup(q))[:8]:
                    title = str(item.get("title") or "")[:90]
                    year = item.get("year")
                    if title:
                        out.append((f"{title} ({year or '?'}) · {kind}", title))
            except Exception as e:  # noqa: BLE001 - autocomplete is best-effort
                log.debug("autocomplete lookup failed: %s", type(e).__name__)
                continue
        return out[:25]

    return search


def _api_loop(core: Core, s: Settings, stop: asyncio.Event, dashboard: DashboardContext | None = None) -> Loop:
    from .api.app import create_app

    async def serve() -> None:
        config = uvicorn.Config(create_app(core, dashboard=dashboard), host=s.api_host, port=s.api_port,
                                log_level="warning",
                                lifespan="off", access_log=False, server_header=False)
        server = uvicorn.Server(config)
        # Our process owns signal handling; uvicorn must not capture SIGTERM/SIGINT.
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        if hasattr(server, "capture_signals"):
            server.capture_signals = contextlib.nullcontext  # type: ignore[method-assign]
        serve_task = asyncio.create_task(server.serve())
        stop_task = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait({serve_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            server.should_exit = True
            stop_task.cancel()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(serve_task, timeout=10)
        if serve_task.done() and serve_task.exception():
            raise serve_task.exception()  # type: ignore[misc]

    return serve


async def build(s: Settings, repo: Repo, stop: asyncio.Event) -> App:
    from .bots.discord_bot import DiscordBot
    from .bots.telegram_bot import TelegramBot
    from .dispatcher.hermes import HermesAdapter
    from .indexers import IndexerGuard
    from .models import Availability
    from .services.bazarr import BazarrClient
    from .services.jellyfin import JellyfinClient
    from .services.opensubtitles import OpenSubtitlesClient
    from .services.prowlarr import ProwlarrClient
    from .services.qbittorrent import QbitClient
    from .services.radarr import RadarrClient
    from .services.sonarr import SonarrClient
    from .vpn import HomeIpProbe, VpnMonitor
    from .workers.dispatcher import DispatcherWorker
    from .workers.health import HealthMonitor
    from .workers.monitor import MonitorWorker
    from .workers.notifier import NotifierWorker
    from .workers.pipeline import PipelineWorker
    from .workers.subtitles import SubtitleWorker

    def opt(cls: Any, url: str) -> Any:
        return cls(s) if url else None

    radarr = opt(RadarrClient, s.radarr_url)
    sonarr = opt(SonarrClient, s.sonarr_url)
    prowlarr = opt(ProwlarrClient, s.prowlarr_url)
    qbit = opt(QbitClient, s.qbit_url)
    jellyfin = opt(JellyfinClient, s.jellyfin_url)
    bazarr = BazarrClient(s) if s.bazarr_url and s.bazarr_status_enabled else None
    opensubs = (OpenSubtitlesClient(s)
                if s.subtitle_provider == "opensubtitles" and s.opensubtitles_api_key.get_secret_value() else None)
    clients = [c for c in (radarr, sonarr, prowlarr, qbit, jellyfin, bazarr, opensubs) if c is not None]

    media_checks = {name: _health_check(c) for name, c in
                    (("radarr", radarr), ("sonarr", sonarr), ("prowlarr", prowlarr), ("qbittorrent", qbit),
                     ("jellyfin", jellyfin)) if c is not None}
    if bazarr is not None:  # optional: BazarrClient has no health(); a read-only status GET stands in
        media_checks["bazarr"] = _status_check(bazarr, "/api/system/status")
    # VPN check: on demand only (before each grab and in onboarding), so it is not a health media check.
    home_ip = HomeIpProbe(s.vpn_home_ip_url)
    vpn_monitor = VpnMonitor(s, qbit=qbit, home_ip_fn=home_ip)
    health = HealthMonitor(s, media_checks=media_checks)
    core = Core(s, repo, health)
    health.bind(core)

    adapter = HermesAdapter(s, is_offline=lambda: health.state is Availability.OFFLINE)
    telegram = TelegramBot(core, hermes_chat=adapter.chat)
    discord_bot = DiscordBot(core, title_search=_title_search(radarr, sonarr)) if s.discord_enabled else None
    core.owner = telegram
    core.users = discord_bot
    telegram.discord = discord_bot  # owner /say relay

    core.vpn = vpn_monitor  # intake gate: a request is refused while the VPN is not live
    arrs = {k: v for k, v in (('movie', radarr), ('tv', sonarr)) if v is not None}
    core.indexers = IndexerGuard(s, repo, arrs) if arrs else None  # intake gate: every indexer down -> heal/refuse
    pipeline = PipelineWorker(core, radarr, sonarr, jellyfin, vpn=vpn_monitor, prowlarr=prowlarr)
    monitor = MonitorWorker(core, radarr, sonarr, qbit, jellyfin)
    subtitles = SubtitleWorker(core, radarr, sonarr, opensubs, bazarr)
    notifier = NotifierWorker(core, telegram)
    dispatcher = DispatcherWorker(core, adapter)

    dashboard = DashboardContext(
        core=core,
        clients={**{k: v for k, v in (("radarr", radarr), ("sonarr", sonarr), ("prowlarr", prowlarr),
                                      ("qbittorrent", qbit), ("jellyfin", jellyfin), ("bazarr", bazarr),
                                      ("opensubtitles", opensubs)) if v is not None},
                 "vpn_monitor": vpn_monitor},
        health=health, hermes=adapter, telegram=telegram, discord=discord_bot,
    )

    app = App(core=core)
    app.loops = {
        "health": lambda: health.run(stop),
        "pipeline": lambda: pipeline.run(stop),
        "monitor": lambda: monitor.run(stop),
        "subtitles": lambda: subtitles.run(stop),
        "notifier": lambda: notifier.run(stop),
        "dispatcher": lambda: dispatcher.run(stop),
        "api": _api_loop(core, s, stop, dashboard),
    }

    async def start() -> None:
        await health.check_once()  # don't advertise "offline" for a full poll interval after boot
        try:
            n = await monitor.reconcile()  # restart recovery before any new side effects
            log.info("reconciled %s in-flight request(s)", n)
        except Exception:
            log.exception("startup reconcile failed; monitor will retry on its normal cycle")
        # A Telegram outage at boot must not block Discord, the workers or the API: start it in the background
        # with backoff (the owner bot is optional for everything except approvals, which simply wait).
        app._background.append(asyncio.create_task(_start_with_retry("telegram", telegram, stop),
                                                   name="telegram-start"))
        if discord_bot is not None:
            await discord_bot.start()

    app._starters.append(start)
    if discord_bot is not None:
        app._closers.append(discord_bot.stop)
    app._closers.append(telegram.stop)
    app._closers.append(adapter.aclose)
    for c in clients:
        app._closers.append(c.aclose)
    app._closers.append(home_ip.aclose)
    return app
