"""VPN at intake and on the approval card (docs/REQUEST_FLOW.md section 7). respx for qBittorrent, ipify and
ipinfo.io; no real network. The home IP must never appear on a card or be looked up at ipinfo."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
import respx

from jellybot import approvals
from jellybot.bots import render
from jellybot.bots.telegram_bot import TelegramBot
from jellybot.models import ApprovalKind
from jellybot.models import RequestState as S
from jellybot.vpn import VpnGeoLookup, VpnStatus
from tests.pipeline_harness import make_core, new_movie, vpn_for, wire_tunnel

VPN_IP = "193.19.207.99"
HOME_IP = "24.184.59.93"
GEO_OK = {"city": "Khadki", "region": "Maharashtra", "country": "IN"}


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as r:
        yield r


class FakeTG:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_message(self, **kw):
        self.sent.append(kw)
        return SimpleNamespace(message_id=len(self.sent))


def ipinfo_route(router, *, status=200, body=GEO_OK):
    return router.get(host="ipinfo.io").mock(return_value=httpx.Response(status, json=body))


# --- region lookup -------------------------------------------------------------------------------------

async def test_check_fills_the_region_of_the_vpn_ip_only_and_caches_it(settings, router):
    wire_tunnel(settings, router, status="connected", ip=VPN_IP, home=HOME_IP)
    geo = ipinfo_route(router)
    vpn = vpn_for(settings)
    st = await vpn.check("R1")
    assert st.ok and st.vpn_ip == VPN_IP
    assert (st.city, st.region, st.country) == ("Khadki", "Maharashtra", "IN")
    assert geo.call_count == 1 and geo.calls.last.request.url.path == f"/{VPN_IP}/json"
    assert all(HOME_IP not in str(c.request.url) for c in router.calls)  # the home IP is never looked up
    again = await vpn.check("R2")
    assert again.region == "Maharashtra" and geo.call_count == 1  # cached per IP for an hour


async def test_region_lookup_failure_leaves_region_unknown_but_the_check_stands(settings, router):
    wire_tunnel(settings, router, status="connected", ip=VPN_IP, home=HOME_IP)
    ipinfo_route(router, status=500, body={})
    st = await vpn_for(settings).check("R1")
    assert st.ok and st.city is None and st.region is None and st.country is None


async def test_region_is_not_looked_up_when_the_vpn_is_not_live(settings, router):
    wire_tunnel(settings, router, status="disconnected", ip=VPN_IP, home=HOME_IP)
    geo = ipinfo_route(router)
    st = await vpn_for(settings).check("R1")
    assert not st.ok and geo.call_count == 0


async def test_geo_lookup_ignores_non_ip_input(router):
    geo = VpnGeoLookup()
    assert await geo("not-an-ip") == {} and await geo(None) == {}
    await geo.aclose()


# --- card line --------------------------------------------------------------------------------------------

def test_live_line_shows_the_full_vpn_ip_and_the_region():
    st = VpnStatus(ok=True, vpn_ip=VPN_IP, city="Khadki", region="Maharashtra", country="IN",
                   checked_at=1_800_000_000.0)
    line = render.vpn_card_line(st)
    assert line.startswith("🔒 qBittorrent VPN: live · 193.19.207.99 · Khadki, Maharashtra, IN · checked ")
    assert HOME_IP not in line


def test_live_line_without_region_says_region_unknown():
    st = VpnStatus(ok=True, vpn_ip=VPN_IP, checked_at=1_800_000_000.0)
    assert "193.19.207.99 · region unknown · checked" in render.vpn_card_line(st)


def test_not_live_line_carries_the_masked_reason():
    st = VpnStatus(ok=False, reasons=["VPN tunnel not connected (qBittorrent: disconnected)"])
    assert render.vpn_card_line(st) == (
        "⚠️ qBittorrent VPN: NOT live (VPN tunnel not connected (qBittorrent: disconnected))")


# --- the card sent to the owner -------------------------------------------------------------------------------

async def _card_text(settings, repo, router, *, status: str) -> str:
    core, _owner = make_core(settings, repo)
    req = await new_movie(core, repo)  # created before the VPN gate is attached (intake is tested in test_core)
    wire_tunnel(settings, router, status=status, ip=VPN_IP, home=HOME_IP)
    ipinfo_route(router)
    core.vpn = vpn_for(settings)
    tg = FakeTG()
    bot = TelegramBot(core, settings, bot=tg)
    await bot.send_approval_card(req, ApprovalKind.REQUEST, "tok" + "0" * 13, {
        "requester": "U", "source": "discord", "media_type": "movie", "title": "Nosferatu", "year": 1922,
        "season": None, "release": {"guid": "g1", "title": "Nosferatu.1922.1080p.WEB-DL.x265-GRP", "size_bytes": 2 * 1024**3,
                                    "seeders": 50, "leechers": 5, "peers": 55, "resolution": 1080},
        "policy_checks": [{"label": "1080p", "ok": True}]})
    return tg.sent[-1]["text"]


async def test_proposal_card_shows_live_vpn_with_full_exit_ip_and_never_the_home_ip(settings, repo, router):
    text = await _card_text(settings, repo, router, status="connected")
    assert "🔒 qBittorrent VPN: live · 193.19.207.99 · Khadki, Maharashtra, IN · checked" in text
    assert "Torrent: <code>Nosferatu.1922.1080p.WEB-DL.x265-GRP</code>" in text
    assert HOME_IP not in text


async def test_proposal_card_shows_not_live_when_the_tunnel_is_down(settings, repo, router):
    text = await _card_text(settings, repo, router, status="disconnected")
    assert "⚠️ qBittorrent VPN: NOT live (VPN tunnel not connected" in text
    assert HOME_IP not in text



async def test_request_card_keyboard_has_approve_reject_and_find_another_within_telegram_limits(settings, repo, router):
    core, _owner = make_core(settings, repo)
    req = await new_movie(core, repo)
    req = await repo.transition(req.id, S.SEARCHING, actor="test")
    req = await repo.transition(req.id, S.AWAITING_APPROVAL, actor="test", expect=S.SEARCHING)
    alt = await core.create_approval_quietly(req, ApprovalKind.ALTERNATIVE, {"action": "alternative"},
                                             proposed_by="system", supersede=False)
    token = await core.propose(req, ApprovalKind.REQUEST, {"title": "Nosferatu", "release": {}}, proposed_by="system",
                               supersede=False)
    tg = FakeTG()
    bot = TelegramBot(core, settings, bot=tg)
    await bot.send_approval_card(req, ApprovalKind.REQUEST, token, {"title": "Nosferatu", "release": {}})
    row = tg.sent[-1]["reply_markup"].inline_keyboard[0]
    assert [b.text for b in row] == ["Approve", "Reject", "Find another"]
    decoded = [approvals.decode_callback(core.callback_secret, b.callback_data) for b in row]
    assert all(len(b.callback_data.encode()) <= 64 for b in row)
    assert decoded[0].token == token and decoded[1].token == token
    assert decoded[2].token == alt and decoded[2].action == "ok"  # "Find another" approves the sibling
