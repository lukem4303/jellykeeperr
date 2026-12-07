"""Regression tests for security review F-01 (serialized writes) and F-05 (atomic decisions)."""
from __future__ import annotations

import asyncio

import pytest

from jellybot import approvals
from jellybot.core import Core
from jellybot.models import ApprovalKind, Availability, MediaType, RequestSource
from jellybot.models import RequestState as S


async def _create(repo, i):
    return await repo.create(source=RequestSource.DISCORD, idempotency_key=f"d:{i}", requester_id=f"u{i}",
                             requester_name="u", media_type=MediaType.MOVIE, title=f"Film {i}", year=2000 + i,
                             season=None)


async def test_concurrent_creates_all_succeed(repo):
    rows = await asyncio.gather(*(_create(repo, i) for i in range(25)))
    assert len({r.id for r in rows}) == 25


async def test_concurrent_transitions_and_plain_writes(repo):
    rows = await asyncio.gather(*(_create(repo, i) for i in range(10)))

    async def churn(r):
        await repo.transition(r.id, S.SEARCHING, actor="t", expect=S.RESOLVING)
        await repo.update_fields(r.id, progress=0.5)
        await repo.kv_set(f"k{r.id}", "v")
        await repo.enqueue_notification("telegram_alert", f"n{r.id}", {"x": 1}, r.id)
        await repo.audit("t", "x", r.id)

    await asyncio.gather(*(churn(r) for r in rows))
    for r in rows:
        assert (await repo.get(r.id)).state == S.SEARCHING.value
        assert await repo.kv_get(f"k{r.id}") == "v"


async def test_plain_write_not_lost_when_other_tx_rolls_back(repo):
    r = await _create(repo, 1)
    started = asyncio.Event()

    async def failing_tx():
        with pytest.raises(RuntimeError):
            async with repo.tx():
                await repo.update_fields(r.id, progress=0.1)
                started.set()
                await asyncio.sleep(0.05)
                raise RuntimeError("boom")

    async def plain_write():
        await started.wait()
        await repo.kv_set("independent", "kept")  # must wait for the tx, then commit on its own

    await asyncio.gather(failing_tx(), plain_write())
    assert await repo.kv_get("independent") == "kept"
    assert (await repo.get(r.id)).progress is None  # rolled back


class _Avail:
    state = Availability.ONLINE

    def summary(self):
        return {}


class _Owner:
    def __init__(self):
        self.cards = []

    async def send_approval_card(self, req, kind, token, body):
        self.cards.append(token)
        return 1

    async def send_alert(self, text, *, request=None):
        pass


async def test_decision_is_atomic_with_transition(settings, repo, monkeypatch):
    core = Core(settings, repo, _Avail())
    core.set_callback_secret(b"s" * 32)
    core.owner = _Owner()
    res = await core.submit_request(source=RequestSource.DISCORD, idempotency_key="x", requester_id="u",
                                    requester_name="U", media_type=MediaType.MOVIE, title="Nosferatu", year=1922,
                                    season=None)
    req = await repo.transition(res.request.id, S.SEARCHING, actor="t")
    req = await repo.transition(req.id, S.AWAITING_APPROVAL, actor="t", expect=S.SEARCHING)
    token = await core.propose(req, ApprovalKind.REQUEST, {"title": "Nosferatu"}, proposed_by="system")
    data = approvals.encode_callback(core.callback_secret, "ok", token)

    async def crash(*a, **k):
        raise RuntimeError("crash between approval and transition")

    monkeypatch.setattr(repo, "transition", crash)
    with pytest.raises(RuntimeError):
        await core.decide(callback_data=data, user_id=111, chat_id=111)
    monkeypatch.undo()
    # Approval rolled back with the failed transition: still pending, still usable.
    assert (await repo.get_approval(token))["status"] == "pending"
    assert "Approved" in await core.decide(callback_data=data, user_id=111, chat_id=111)
    assert (await repo.get(res.request.id)).state == S.GRABBING.value


async def test_expired_callback_reports_expired(settings, repo):
    core = Core(settings, repo, _Avail())
    core.set_callback_secret(b"s" * 32)
    r = await _create(repo, 1)
    tok = await repo.create_approval(r.id, ApprovalKind.REQUEST, {}, approvals.payload_hash({}),
                                     proposed_by="system", ttl_s=-1)
    msg = await core.decide(callback_data=approvals.encode_callback(core.callback_secret, "ok", tok),
                            user_id=111, chat_id=111)
    assert "expired" in msg


async def test_expire_and_prune(repo):
    import time as _t
    r = await _create(repo, 1)
    old = await repo.create_approval(r.id, ApprovalKind.REQUEST, {}, "h", proposed_by="system", ttl_s=-1)
    live = await repo.create_approval(r.id, ApprovalKind.CANCEL, {}, "h2", proposed_by="system", ttl_s=600)
    expired = await repo.expire_approvals()
    assert [e["token"] for e in expired] == [old]
    assert (await repo.get_approval(old))["status"] == "expired"
    assert (await repo.get_approval(live))["status"] == "pending"
    await repo.audit("t", "x", r.id)
    counts = await repo.prune(older_than_s=-10)  # everything is "old"
    assert counts["audit"] >= 1
    assert await repo.get(r.id) is not None and await repo.get_approval(old) is not None
    assert _t.time() > 0
