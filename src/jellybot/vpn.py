"""VPN protection: is qBittorrent's tunnel connected, and is its IP different from this host's home IP?

Jellykeeperr never talks to gluetun. Prowlarr and qBittorrent share gluetun's network namespace (owner's compose),
so qBittorrent's view is the tunnel's view:

* `server_state.connection_status == "connected"` (sync/maindata) is the liveness signal. When the tunnel drops
  the kill switch reports "disconnected"/"firewalled" and the external address goes stale.
* `server_state.last_external_address_v4` is the IP trackers see (the VPN exit).
* the home IP comes from `vpn_home_ip_url` (HomeIpProbe, cached 10 min).

The check is on demand only: `VpnMonitor.check()` runs before every grab and in the onboarding test. Nothing
polls it, it does not affect availability, and its verdict is never cached for grabs. Every IP shown to the
owner goes through `mask_ip` (first two IPv4 octets only).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from .config import Settings
from .sanitize import redact
from .services.base import ServiceError

log = logging.getLogger(__name__)

CONNECTED = "connected"
PROBE_TIMEOUT_S = 10.0
HOME_IP_TTL_OK_S = 600.0
HOME_IP_TTL_FAIL_S = 60.0

HomeIpFn = Callable[[], Awaitable[str | None]]
IPINFO_URL = "https://ipinfo.io/{ip}/json"  # looked up for the VPN exit IP only, never the home IP
GEO_TTL_OK_S = 3600.0  # region per IP: 1 h
GEO_TTL_FAIL_S = 60.0


@dataclass(slots=True)
class VpnStatus:
    ok: bool
    vpn_ip: str | None = None  # qBittorrent's external IP (full; never shown unmasked)
    home_ip: str | None = None  # full; never shown unmasked
    connection_status: str | None = None  # qBittorrent's connection_status, e.g. "connected"
    reasons: list[str] = field(default_factory=list)  # masked; why ok is False
    checked_at: float = 0.0
    city: str | None = None  # region of the VPN exit IP (ipinfo.io), filled by VpnMonitor.check when ok
    region: str | None = None
    country: str | None = None


def mask_ip(ip: str | None) -> str:
    """193.19.207.99 -> 193.19.x.x. IPv4 keeps two octets; anything else is fully masked."""
    if not ip:
        return "n/a"
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return "n/a"
    if addr.version == 4:
        a, b, *_ = str(addr).split(".")
        return f"{a}.{b}.x.x"
    return "[ipv6 masked]"


def _valid_ip(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return None


def _code(e: BaseException) -> str:
    return e.code if isinstance(e, ServiceError) else type(e).__name__


async def _probe(fn: Callable[[], Awaitable[Any]]) -> tuple[Any, str | None]:
    """(value, None) or (None, error code). Never raises."""
    try:
        return await asyncio.wait_for(fn(), timeout=PROBE_TIMEOUT_S), None
    except Exception as e:  # noqa: BLE001 - a failed probe is a reason, never an exception
        return None, _code(e)


async def _no_home_ip() -> None:
    return None


class HomeIpProbe:
    """This host's own public IP (a plain GET, not through the VPN). Cached: 10 min on success, 1 min on failure.
    An empty URL means "unknown"."""

    def __init__(self, url: str, *, transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], float] = time.time):
        self.url = url
        self._clock = clock
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(PROBE_TIMEOUT_S), transport=transport,
                                         follow_redirects=False)
        self._value: str | None = None
        self._until = 0.0
        self._lock = asyncio.Lock()

    async def __call__(self) -> str | None:
        if not self.url:
            return None
        async with self._lock:
            now = self._clock()
            if now >= self._until:
                self._value = await self._fetch()
                self._until = now + (HOME_IP_TTL_OK_S if self._value else HOME_IP_TTL_FAIL_S)
            return self._value

    async def _fetch(self) -> str | None:
        try:
            resp = await self._client.get(self.url)
            if resp.status_code != 200:
                return None
            return _valid_ip(resp.json().get("ip"))
        except Exception:  # noqa: BLE001 - unknown home IP is a valid state
            log.info("home IP lookup failed")
            return None

    async def aclose(self) -> None:
        await self._client.aclose()


class VpnGeoLookup:
    """City/region/country of the VPN exit IP via ipinfo.io. Cached per IP (1 h; failures 1 min). Never raises:
    an empty dict means "region unknown"."""

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(PROBE_TIMEOUT_S), transport=transport,
                                         follow_redirects=False)
        self._cache: dict[str, tuple[float, dict[str, str | None]]] = {}

    async def __call__(self, ip: str | None) -> dict[str, str | None]:
        valid = _valid_ip(ip)
        if valid is None:
            return {}
        now = self._clock()
        hit = self._cache.get(valid)
        if hit is not None and hit[0] > now:
            return dict(hit[1])
        data = await self._fetch(valid)
        self._cache[valid] = (now + (GEO_TTL_OK_S if data else GEO_TTL_FAIL_S), data)
        return dict(data)

    async def _fetch(self, ip: str) -> dict[str, str | None]:
        try:
            resp = await self._client.get(IPINFO_URL.format(ip=ip))
            if resp.status_code != 200:
                return {}
            body = resp.json()
        except Exception:  # noqa: BLE001 - an unknown region is a valid state
            log.info("VPN region lookup failed")
            return {}
        if not isinstance(body, dict):
            return {}
        out = {k: str(body[k]).strip() or None for k in ("city", "region", "country")
               if isinstance(body.get(k), str) and body[k].strip()}
        return out if out.get("region") or out.get("city") or out.get("country") else {}

    async def aclose(self) -> None:
        await self._client.aclose()


async def check_vpn(qbit: Any, home_ip_fn: HomeIpFn, *, clock: Callable[[], float] = time.time) -> VpnStatus:
    """Never raises. ok only when qBittorrent answers, its tunnel is connected, its external IP is known, and the
    home IP is unknown or different from it. Every failed condition adds one masked reason."""
    async def tunnel() -> dict[str, str | None]:
        return await qbit.tunnel_state()

    (state, qerr), (home_raw, herr) = await asyncio.gather(_probe(tunnel), _probe(home_ip_fn))
    reasons: list[str] = []
    conn: str | None = None
    vpn_ip: str | None = None
    if qerr:
        reasons.append(f"qBittorrent unreachable ({qerr})")
    else:
        conn = state.get("connection_status")
        vpn_ip = _valid_ip(state.get("external_ip"))
        if conn != CONNECTED:
            reasons.append(f"VPN tunnel not connected (qBittorrent: {redact(conn or 'no status', limit=40)})")
        if vpn_ip is None:
            reasons.append("qBittorrent external IP unknown")
    home_ip = None if herr else _valid_ip(home_raw)
    home_same = bool(vpn_ip and home_ip and vpn_ip == home_ip)
    if home_same:
        reasons.append(f"qBittorrent external IP {mask_ip(vpn_ip)} is this host's home IP (tunnel not in use)")
    ok = conn == CONNECTED and vpn_ip is not None and not home_same
    return VpnStatus(ok=ok, vpn_ip=vpn_ip, home_ip=home_ip, connection_status=conn, reasons=reasons,
                     checked_at=clock())


class VpnMonitor:
    """Holds the LAST on-demand result (`last`, `last_label`). Nothing polls it; `check()` runs the probes."""

    def __init__(self, settings: Settings, *, qbit: Any = None, home_ip_fn: HomeIpFn | None = None,
                 clock: Callable[[], float] = time.time, geo_fn: Callable[[str | None], Awaitable[dict]] | None = None):
        self.s = settings
        self.qbit = qbit
        self._home_ip_fn = home_ip_fn
        self._clock = clock
        self._geo_fn = geo_fn  # default: VpnGeoLookup (created on first use)
        self.last: VpnStatus | None = None
        self.last_label = ""  # who asked: a request public id, or "onboarding"

    @property
    def configured(self) -> bool:
        return bool(self.s.vpn_check_enabled) and self.qbit is not None and bool(self.qbit.configured)

    @property
    def unconfigured_reason(self) -> str:
        if not self.s.vpn_check_enabled:
            return "VPN check disabled (JELLYBOT_VPN_CHECK_ENABLED=false)"
        return "qBittorrent not configured (JELLYBOT_QBIT_URL)"

    async def _locate(self, status: VpnStatus) -> None:
        """Region of the VPN exit IP (never the home IP). Failure leaves the fields empty = "region unknown"."""
        if self._geo_fn is None:
            self._geo_fn = VpnGeoLookup(clock=self._clock).__call__
        try:
            geo = await self._geo_fn(status.vpn_ip)
        except Exception:  # noqa: BLE001 - region is decoration; the check verdict stands
            geo = {}
        if isinstance(geo, dict):
            status.city, status.region, status.country = geo.get("city"), geo.get("region"), geo.get("country")

    async def check(self, label: str = "") -> VpnStatus:
        """Run the check now and store it as `last`. Never raises. Not configured -> ok=False, nothing stored."""
        if not self.configured:
            return VpnStatus(ok=False, reasons=[self.unconfigured_reason], checked_at=self._clock())
        status = await check_vpn(self.qbit, self._home_ip_fn or _no_home_ip, clock=self._clock)
        if status.ok:
            await self._locate(status)
        self.last = status
        self.last_label = label
        return status
