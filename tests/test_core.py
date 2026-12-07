from __future__ import annotations

import json

import pytest

from jellybot import approvals
from jellybot.core import (
    OFFLINE_MESSAGE,
    SEASON_FORMAT_MESSAGE,
    TV_SEASON_MESSAGE,
    YEAR_REQUIRED_MESSAGE,
    Core,
    parse_season,
)
from jellybot.models import ApprovalKind, Availability, MediaType, RequestSource
from jellybot.models import RequestState as S


class FakeAvail:
    def __init__(self, st=Availability.ONLINE):
        self.state = st

    def summary(self):
        return {}


class FakeOwner:
    def __init__(self):
        self.cards = []
        self.alerts = []

    async def send_approval_card(self, req, kind, token, body):
        self.cards.append((req.public_id, kind, token))
        return 99

    async def send_alert(self, text, *, request=None):
        self.alerts.append(text)


class FakeVpn:
    def __init__(self, ok=True):
        self.ok = ok
        self.configured = True
        self.checks = 0

    async def check(self, label=""):
        from jellybot.vpn import VpnStatus

        self.checks += 1
        return VpnStatus(ok=self.ok, vpn_ip="193.19.207.99" if self.ok else None,
                         reasons=[] if self.ok else ["VPN tunnel not connected (qBittorrent: stalledUP)"])


def make(settings, repo, st=Availability.ONLINE):
    c = Core(settings, repo, FakeAvail(st))
    c.set_callback_secret(b"s" * 32)
    c.owner = FakeOwner()
    return c


async def submit(c, key="d:1", **kw):
    args = {"source": RequestSource.DISCORD, "idempotency_key": key, "requester_id": "u", "requester_name": "U",
            "media_type": MediaType.MOVIE, "title": "Nosferatu", "year": 1922, "season": None}
    args.update(kw)
    return await c.submit_request(**args)


async def propose_request(c, repo, req):
    """What the pipeline does after a search: SEARCHING -> AWAITING_APPROVAL with one REQUEST card."""
    req = await repo.transition(req.id, S.SEARCHING, actor="test")
    req = await repo.transition(req.id, S.AWAITING_APPROVAL, actor="test", expect=S.SEARCHING)
    return await c.propose(req, ApprovalKind.REQUEST, {"title": req.title}, proposed_by="system")


async def test_offline_rejects_new_requests(settings, repo):
    s = settings.model_copy(update={"ai_required_for_requests": True})
    r = await submit(make(s, repo, Availability.OFFLINE))
    assert not r.ok and r.message == OFFLINE_MESSAGE


async def test_offline_ai_accepts_requests_by_default(settings, repo):
    r = await submit(make(settings, repo, Availability.OFFLINE))
    assert r.ok


async def test_submit_creates_resolving_request_and_sends_no_card(settings, repo):
    c = make(settings, repo)
    r = await submit(c)
    assert r.ok and r.request.state == S.RESOLVING.value
    assert c.owner.cards == []
    assert c.wake.pipeline.is_set()


async def test_movie_without_year_is_rejected_with_the_exact_message(settings, repo):
    c = make(settings, repo)
    r = await submit(c, year=None)
    assert not r.ok
    assert r.message == YEAR_REQUIRED_MESSAGE
    assert "release year" in r.message and "type:tv season:s01" in r.message
    assert await repo.list_by_state(["resolving"]) == []


async def test_owner_approval_moves_to_grabbing_and_records_the_release(settings, repo):
    c = make(settings, repo)
    r = await submit(c)
    token = await propose_request(c, repo, r.request)
    data = approvals.encode_callback(c.callback_secret, "ok", token)
    msg = await c.decide(callback_data=data, user_id=111, chat_id=111)
    assert msg.startswith("Approved")
    assert (await repo.get(r.request.id)).state == S.GRABBING.value
    stored = json.loads(await repo.kv_get(f"approved_release:{r.request.id}"))
    assert stored["kind"] == "request" and stored["request_id"] == r.request.public_id
    # replay
    assert "no longer valid" in await c.decide(callback_data=data, user_id=111, chat_id=111)


async def test_non_owner_and_group_chat_cannot_approve(settings, repo):
    c = make(settings, repo)
    r = await submit(c)
    token = await propose_request(c, repo, r.request)
    data = approvals.encode_callback(c.callback_secret, "ok", token)
    assert await c.decide(callback_data=data, user_id=222, chat_id=111) == "Not authorized."
    assert await c.decide(callback_data=data, user_id=111, chat_id=-100123) == "Not authorized."
    assert (await repo.get(r.request.id)).state == S.AWAITING_APPROVAL.value


async def test_rejecting_the_request_rejects_it_and_withdraws_the_find_another_sibling(settings, repo):
    c = make(settings, repo)
    r = await submit(c)
    token = await propose_request(c, repo, r.request)
    alt = await c.create_approval_quietly(await repo.get(r.request.id), ApprovalKind.ALTERNATIVE, {"guid": "g"},
                                          proposed_by="system", supersede=False)
    data = approvals.encode_callback(c.callback_secret, "no", token)
    assert (await c.decide(callback_data=data, user_id=111, chat_id=111)).startswith("Rejected")
    assert (await repo.get(r.request.id)).state == S.REJECTED.value
    assert (await repo.get_approval(alt))["status"] == "superseded"


async def test_tv_requires_season_and_quota(settings, repo):
    c = make(settings, repo)
    r = await c.submit_request(source=RequestSource.DISCORD, idempotency_key="x", requester_id="u",
                               requester_name="U", media_type=MediaType.TV, title="Flash Gordon", year=1954, season=None)
    assert not r.ok and r.message == TV_SEASON_MESSAGE == "Please include the season, e.g. season:s01"
    settings.user_active_request_limit = 1
    assert (await submit(c, "a")).ok
    r2 = await submit(c, "b", title="Charade", year=1963)
    assert not r2.ok and "active requests" in r2.message


@pytest.mark.parametrize("text,expected", [("s01", 1), ("S1", 1), ("season 1", 1), ("1", 1), ("Season 12", 12),
                                           (3, 3), (None, None), ("", None)])
def test_parse_season_accepts_every_documented_form(text, expected):
    assert parse_season(text) == expected


@pytest.mark.parametrize("text", ["first", "s", "1x", "-1", "season"])
def test_parse_season_rejects_other_text(text):
    with pytest.raises(ValueError):
        parse_season(text)


async def test_tv_season_text_is_parsed_and_stored_as_int(settings, repo):
    c = make(settings, repo)
    r = await submit(c, media_type=MediaType.TV, title="The Lucy Show", year=1962, season="season 3")
    assert r.ok and r.request.season == 3
    bad = await submit(c, "bad", media_type=MediaType.TV, title="The Lucy Show", season="third")
    assert not bad.ok and bad.message == SEASON_FORMAT_MESSAGE


async def test_intake_refuses_when_the_vpn_is_not_live_and_alerts_once(settings, repo):
    c = make(settings, repo)
    c.vpn = FakeVpn(ok=False)
    first = await submit(c, "v1")
    second = await submit(c, "v2")
    assert not first.ok and first.message == (
        "Downloads are paused right now (VPN not live). Please try again later.")
    assert not second.ok
    assert await repo.list_by_state(["resolving"]) == []
    assert len(c.owner.alerts) == 1


async def test_intake_passes_when_the_vpn_is_live(settings, repo):
    c = make(settings, repo)
    c.vpn = FakeVpn(ok=True)
    assert (await submit(c)).ok
    assert c.vpn.checks == 1
