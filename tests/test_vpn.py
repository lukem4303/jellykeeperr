"""VPN protection: check_vpn matrix, on-demand VpnMonitor, HomeIpProbe cache, masking, widget, onboarding,
metrics and config. All HTTP is respx-mocked; no real network."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
import respx
from pydantic import SecretStr

from jellybot import vpn as vpn_mod
from jellybot.config import Settings
from jellybot.dashboard import metrics, onboarding, widgets
from jellybot.dashboard.types import DashboardContext
from jellybot.models import Availability
from jellybot.services.qbittorrent import QbitClient
from jellybot.vpn import HomeIpProbe, VpnMonitor, check_vpn, mask_ip

HOME = "24.184.59.93"
TUNNEL = "193.19.207.99"
QBIT = "http://qbit.test"
IPIFY = "https://api.ipify.org?format=json"


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as r:
        yield r


@pytest.fixture
def vpn_settings(settings):
    settings.qbit_url = QBIT
    settings.qbit_username = ""  # API-key mode: no login round trip
    settings.qbit_password = SecretStr("apikey-123456")
    settings.vpn_home_ip_url = IPIFY
    return settings


def maindata(router, *, status="connected", ip=TUNNEL, code=200):
    state: dict = {}
    if status is not None:
        state["connection_status"] = status
    if ip is not None:
        state["last_external_address_v4"] = ip
    body = {"server_state": state} if code == 200 else {}
    return router.get(path="/api/v2/sync/maindata").mock(return_value=httpx.Response(code, json=body))


def ipify(router, ip=HOME, code=200):
    return router.get(host="api.ipify.org").mock(return_value=httpx.Response(code, json={"ip": ip}))


async def home_fn(value):
    async def fn():
        return value
    return fn


# --- masking -------------------------------------------------------------------------------------

@pytest.mark.parametrize("ip, masked", [
    ("193.19.207.99", "193.19.x.x"),
    ("24.184.59.93", "24.184.x.x"),
    (None, "n/a"),
    ("not-an-ip", "n/a"),
    ("2001:db8::1", "[ipv6 masked]"),
])
def test_mask_ip_keeps_two_octets_only(ip, masked):
    assert mask_ip(ip) == masked


# --- check_vpn matrix ------------------------------------------------------------------------------

CASES = [
    pytest.param("connected", TUNNEL, HOME, True, id="connected-differs-from-home"),
    pytest.param("connected", TUNNEL, None, True, id="home-ip-unknown-still-ok"),
    pytest.param("connected", HOME, HOME, False, id="tunnel-ip-is-home-ip"),
    pytest.param("disconnected", TUNNEL, HOME, False, id="disconnected-but-last-ip-differs-is-not-ok"),
    pytest.param("firewalled", TUNNEL, HOME, False, id="firewalled"),
    pytest.param("connected", "", HOME, False, id="no-external-ip"),
    pytest.param(None, TUNNEL, HOME, False, id="no-connection-status"),
]


@pytest.mark.parametrize("status, ip, home, expected", CASES)
async def test_check_vpn_matrix(router, vpn_settings, status, ip, home, expected):
    maindata(router, status=status, ip=ip)
    st = await check_vpn(QbitClient(vpn_settings, retries=0), await home_fn(home))
    assert st.ok is expected, st
    assert (not st.ok) == bool(st.reasons), st.reasons  # every failure has a reason, and only failures do
    assert st.connection_status == status
    assert st.vpn_ip == (ip or None)
    assert st.home_ip == home
    assert st.checked_at > 0


async def test_failure_reasons_never_show_full_ips(router, vpn_settings):
    maindata(router, status="connected", ip=HOME)  # tunnel is really the home line
    st = await check_vpn(QbitClient(vpn_settings, retries=0), await home_fn(HOME))
    text = " ".join(st.reasons)
    assert HOME not in text and "24.184.x.x" in text


async def test_qbit_unreachable_is_a_reason_not_an_exception(router, vpn_settings):
    router.get(path="/api/v2/sync/maindata").mock(side_effect=httpx.ConnectError("refused"))
    st = await check_vpn(QbitClient(vpn_settings, retries=0), await home_fn(HOME))
    assert st.ok is False and st.connection_status is None
    assert any("unreachable" in r for r in st.reasons)


async def test_qbit_auth_error_is_a_reason(router, vpn_settings):
    maindata(router, code=403)
    st = await check_vpn(QbitClient(vpn_settings, retries=0), await home_fn(HOME))
    assert st.ok is False and "auth" in " ".join(st.reasons)


async def test_unexpected_exceptions_never_escape(router, vpn_settings):
    class Broken:
        async def tunnel_state(self):
            raise RuntimeError("boom")

    async def home_raises():
        raise ValueError("nope")

    st = await check_vpn(Broken(), home_raises)
    assert st.ok is False and "RuntimeError" in " ".join(st.reasons)
    maindata(router, status="connected", ip=TUNNEL)
    st2 = await check_vpn(QbitClient(vpn_settings, retries=0), home_raises)  # home failure = unknown home IP
    assert st2.ok is True and st2.home_ip is None


# --- HomeIpProbe -------------------------------------------------------------------------------------

async def test_home_ip_cached_ten_minutes(router):
    route = ipify(router)
    now = [1000.0]
    probe = HomeIpProbe(IPIFY, clock=lambda: now[0])
    assert await probe() == HOME
    now[0] += 599
    assert await probe() == HOME and route.call_count == 1
    now[0] += 2
    assert await probe() == HOME and route.call_count == 2


async def test_home_ip_failure_is_unknown_and_retried_after_a_minute(router):
    route = ipify(router, code=500)
    now = [0.0]
    probe = HomeIpProbe(IPIFY, clock=lambda: now[0])
    assert await probe() is None
    now[0] += 30
    assert await probe() is None and route.call_count == 1
    now[0] += 31
    assert await probe() is None and route.call_count == 2


async def test_home_ip_invalid_body_and_empty_url(router):
    ipify(router, ip="not-an-ip")
    assert await HomeIpProbe(IPIFY)() is None
    route = router.get(host="never.example").mock(return_value=httpx.Response(200, json={"ip": HOME}))
    assert await HomeIpProbe("")() is None
    assert route.call_count == 0


# --- VpnMonitor: on demand only, last result kept ---------------------------------------------------

async def test_monitor_not_configured_reports_reason_and_stores_nothing(router, vpn_settings):
    st = await VpnMonitor(vpn_settings, qbit=None).check()
    assert st.ok is False and st.reasons == ["qBittorrent not configured (JELLYBOT_QBIT_URL)"]
    vpn_settings.vpn_check_enabled = False
    monitor = VpnMonitor(vpn_settings, qbit=QbitClient(vpn_settings, retries=0))
    assert (await monitor.check()).reasons == ["VPN check disabled (JELLYBOT_VPN_CHECK_ENABLED=false)"]
    assert monitor.last is None and monitor.configured is False


async def test_monitor_never_polls_and_checks_each_time(router, vpn_settings):
    route = maindata(router, status="connected", ip=TUNNEL)
    ipify(router)
    monitor = VpnMonitor(vpn_settings, qbit=QbitClient(vpn_settings, retries=0), home_ip_fn=HomeIpProbe(IPIFY))
    assert monitor.last is None and route.call_count == 0  # constructing never probes
    first = await monitor.check(label="R1")
    assert first.ok and monitor.last is first and monitor.last_label == "R1"
    route.mock(return_value=httpx.Response(200, json={"server_state": {"connection_status": "disconnected",
                                                                        "last_external_address_v4": TUNNEL}}))
    second = await monitor.check(label="R2")
    assert second.ok is False  # the verdict is not cached between grabs
    assert route.call_count == 2 and monitor.last is second and monitor.last_label == "R2"


# --- widget (no network, shows the last result) ---------------------------------------------------------

class FakeHealth:
    def __init__(self, prowlarr_ok: bool | None = None):
        self.components = {} if prowlarr_ok is None else {"prowlarr": {"ok": prowlarr_ok, "detail": "ok",
                                                                         "checked_at": 1.0}}

    def summary(self):
        return {"components": self.components}


def vpn_ctx(settings, monitor, *, prowlarr_ok: bool | None = None, prowlarr_client=None) -> DashboardContext:
    clients = {"vpn_monitor": monitor}
    if prowlarr_client is not None:
        clients["prowlarr"] = prowlarr_client
    return DashboardContext(core=SimpleNamespace(s=settings, repo=None), clients=clients,
                            health=FakeHealth(prowlarr_ok), hermes=None, telegram=None, discord=None)


def items_by_name(widget) -> dict:
    return {i["name"]: i for i in widget.data["items"]}


async def test_widget_not_configured_is_idle(vpn_settings):
    (w,) = await widgets.vpn(vpn_ctx(vpn_settings, VpnMonitor(vpn_settings, qbit=None)))
    assert w.id == "vpn" and w.order == 45 and w.kind == "health" and w.title == "VPN protection"
    assert {i["status"] for i in w.data["items"]} == {"idle"}


async def test_widget_before_first_check_says_so(vpn_settings):
    monitor = VpnMonitor(vpn_settings, qbit=QbitClient(vpn_settings, retries=0))
    (w,) = await widgets.vpn(vpn_ctx(vpn_settings, monitor, prowlarr_ok=True))
    assert items_by_name(w)["Last check"]["detail"] == "Not checked yet, runs before each download"
    assert items_by_name(w)["Prowlarr"]["status"] == "idle"


async def test_widget_shows_last_result_without_network_and_masks_home_ip(router, vpn_settings):
    maindata(router, status="connected", ip=TUNNEL)
    ipify(router)
    monitor = VpnMonitor(vpn_settings, qbit=QbitClient(vpn_settings, retries=0), home_ip_fn=HomeIpProbe(IPIFY))
    await monitor.check(label="R14")
    calls_before = sum(c.call_count for c in router.routes if c.call_count)
    (w,) = await widgets.vpn(vpn_ctx(vpn_settings, monitor, prowlarr_ok=True))
    assert sum(c.call_count for c in router.routes if c.call_count) == calls_before  # widget made no requests
    text = json.dumps(w.to_dict())
    assert HOME not in text and TUNNEL not in text
    items = items_by_name(w)
    assert items["Last check"]["status"] == "ok" and "before R14" in items["Last check"]["detail"]
    assert items["VPN tunnel"]["status"] == "ok" and "193.19.x.x" in items["VPN tunnel"]["detail"]
    assert items["Home IP not exposed"]["status"] == "ok" and "24.184.x.x" in items["Home IP not exposed"]["detail"]
    assert items["qBittorrent"]["status"] == "ok"
    assert items["Prowlarr"] == {"name": "Prowlarr", "status": "ok", "detail": "same VPN network as qBittorrent"}


async def test_widget_disconnected_fails_tunnel_and_prowlarr(router, vpn_settings):
    maindata(router, status="disconnected", ip=TUNNEL)
    ipify(router)
    monitor = VpnMonitor(vpn_settings, qbit=QbitClient(vpn_settings, retries=0), home_ip_fn=HomeIpProbe(IPIFY))
    await monitor.check(label="R3")
    (w,) = await widgets.vpn(vpn_ctx(vpn_settings, monitor, prowlarr_ok=True))
    items = items_by_name(w)
    assert items["Last check"]["status"] == "bad"
    assert items["VPN tunnel"]["status"] == "bad" and "disconnected" in items["VPN tunnel"]["detail"]
    assert items["Prowlarr"]["status"] == "bad" and "VPN check failing" in items["Prowlarr"]["detail"]


async def test_widget_prowlarr_down_is_bad_even_when_vpn_ok(router, vpn_settings):
    maindata(router, status="connected", ip=TUNNEL)
    monitor = VpnMonitor(vpn_settings, qbit=QbitClient(vpn_settings, retries=0))
    await monitor.check(label="R4")
    (w,) = await widgets.vpn(vpn_ctx(vpn_settings, monitor, prowlarr_ok=False))
    assert items_by_name(w)["Prowlarr"]["status"] == "bad"


# --- onboarding media step: Prowlarr required, VPN protection check -----------------------------------

class FakeArr:
    def __init__(self, ok: bool = True):
        self.ok = ok

    async def health(self):
        return {"ok": self.ok, "version": "1.0" if self.ok else None, "error": None if self.ok else "unreachable"}

    async def quality_profile_id(self):
        return 7

    async def root_folder_path(self):
        return "/movies"


def media_ctx(settings, repo, monitor, *, prowlarr: FakeArr | None) -> DashboardContext:
    clients = {"radarr": FakeArr(), "sonarr": FakeArr(), "qbittorrent": FakeArr(), "jellyfin": FakeArr(),
               "vpn_monitor": monitor}
    if prowlarr is not None:
        clients["prowlarr"] = prowlarr
    return DashboardContext(core=SimpleNamespace(s=settings, repo=repo), clients=clients,
                            health=FakeHealth(), hermes=None, telegram=None, discord=None)


def check_named(res, name):
    return next(c for c in res.checks if c.name == name)


async def test_media_step_passes_with_prowlarr_and_vpn_ok(router, vpn_settings, repo):
    maindata(router, status="connected", ip=TUNNEL)
    ipify(router)
    monitor = VpnMonitor(vpn_settings, qbit=QbitClient(vpn_settings, retries=0), home_ip_fn=HomeIpProbe(IPIFY))
    res = await onboarding._media_test(media_ctx(vpn_settings, repo, monitor, prowlarr=FakeArr()))
    assert res.status == "passed", res
    detail = check_named(res, "VPN protection").detail
    assert "exit 193.19.x.x" in detail and "differs from home IP" in detail
    assert HOME not in json.dumps(res.to_dict()) and TUNNEL not in json.dumps(res.to_dict())


async def test_media_step_fails_when_prowlarr_missing(router, vpn_settings, repo):
    maindata(router, status="connected", ip=TUNNEL)
    ipify(router)
    monitor = VpnMonitor(vpn_settings, qbit=QbitClient(vpn_settings, retries=0), home_ip_fn=HomeIpProbe(IPIFY))
    res = await onboarding._media_test(media_ctx(vpn_settings, repo, monitor, prowlarr=None))
    assert res.status == "failed"
    prow = check_named(res, "Prowlarr")
    assert prow.ok is False and "JELLYBOT_PROWLARR_URL" in prow.hint


async def test_media_step_fails_when_vpn_not_connected(router, vpn_settings, repo):
    maindata(router, status="disconnected", ip=TUNNEL)
    ipify(router)
    monitor = VpnMonitor(vpn_settings, qbit=QbitClient(vpn_settings, retries=0), home_ip_fn=HomeIpProbe(IPIFY))
    res = await onboarding._media_test(media_ctx(vpn_settings, repo, monitor, prowlarr=FakeArr()))
    assert res.status == "failed"
    vpn_check = check_named(res, "VPN protection")
    assert vpn_check.ok is False and "exit IP" in vpn_check.hint
    assert HOME not in json.dumps(res.to_dict())


async def test_media_step_vpn_not_configured_fails_with_hint(vpn_settings, repo):
    monitor = VpnMonitor(vpn_settings, qbit=None)
    res = await onboarding._media_test(media_ctx(vpn_settings, repo, monitor, prowlarr=FakeArr()))
    assert res.status == "failed"
    assert "JELLYBOT_QBIT_URL" in check_named(res, "VPN protection").hint


# --- metrics ---------------------------------------------------------------------------------------------

class MetricsHealth(FakeHealth):
    state = Availability.ONLINE


async def test_metrics_vpn_lines(router, vpn_settings, repo):
    ctx = DashboardContext(core=SimpleNamespace(s=vpn_settings, repo=repo), clients={}, health=MetricsHealth(),
                           hermes=None, telegram=None, discord=None)
    text = await metrics.render_prometheus(ctx)
    assert "jellybot_vpn_ok" not in text  # never checked: no sample

    maindata(router, status="connected", ip=TUNNEL)
    ipify(router)
    monitor = VpnMonitor(vpn_settings, qbit=QbitClient(vpn_settings, retries=0), home_ip_fn=HomeIpProbe(IPIFY))
    ctx.clients["vpn_monitor"] = monitor
    await monitor.check(label="R1")
    text = await metrics.render_prometheus(ctx)
    assert "\njellybot_vpn_ok 1\n" in text
    assert "jellybot_vpn_last_check_timestamp_seconds " in text
    assert HOME not in text and TUNNEL not in text


# --- qBittorrent probe and config ----------------------------------------------------------------------

async def test_qbit_tunnel_state_parses_and_drops_empty_values(router, vpn_settings):
    maindata(router, status="connected", ip="")
    state = await QbitClient(vpn_settings, retries=0).tunnel_state()
    assert state == {"connection_status": "connected", "external_ip": None}
    router.get(path="/api/v2/sync/maindata").mock(return_value=httpx.Response(200, json={}))
    assert await QbitClient(vpn_settings, retries=0).tunnel_state() == {"connection_status": None,
                                                                         "external_ip": None}


def test_vpn_settings_defaults_and_env(monkeypatch):
    s = Settings(_env_file=None)
    assert s.vpn_check_enabled is True and s.vpn_required is True
    assert s.vpn_home_ip_url == "https://api.ipify.org?format=json"
    monkeypatch.setenv("JELLYBOT_VPN_REQUIRED", "false")
    monkeypatch.setenv("JELLYBOT_VPN_CHECK_ENABLED", "false")
    s2 = Settings(_env_file=None)
    assert s2.vpn_required is False and s2.vpn_check_enabled is False


def test_vpn_module_exports():
    assert vpn_mod.CONNECTED == "connected"
