"""Outbox delivery for owner notifications: superseded cards are skipped, alerts go out, run() stops."""

from __future__ import annotations

import asyncio

from jellybot import approvals
from jellybot.core import Core
from jellybot.models import ApprovalKind, Availability, MediaType, RequestSource
from jellybot.workers.notifier import NotifierWorker


class FakeAvail:
    state = Availability.ONLINE

    def summary(self) -> dict:
        return {}


class FakeOwner:
    """Implements core.OwnerNotifier; records deliveries instead of calling Telegram."""

    def __init__(self):
        self.cards: list[tuple[str, ApprovalKind, str]] = []
        self.alerts: list[tuple[str, str | None]] = []
        self.plain: list[str] = []
        self.fail_alerts = False
        self.fail_plain = False
        self.fail_cards = False

    async def send_approval_card(self, req, kind, token, body):
        if self.fail_cards:
            raise RuntimeError("telegram down")
        self.cards.append((req.public_id, kind, token))
        return 99

    async def send_alert(self, text, *, request=None):
        if self.fail_alerts:
            raise RuntimeError("telegram down")
        self.alerts.append((text, request.public_id if request else None))

    async def send_plain_alert(self, text):
        if self.fail_plain:
            raise RuntimeError("telegram down")
        self.plain.append(text)


def build(settings, repo):
    core = Core(settings, repo, FakeAvail())
    core.set_callback_secret(b"n" * 32)
    owner = FakeOwner()
    core.owner = owner
    return core, owner


async def new_request(repo, key: str, title: str):
    return await repo.create(source=RequestSource.DISCORD, idempotency_key=key, requester_id="1",
                             requester_name="Alice", media_type=MediaType.MOVIE, title=title, year=2020,
                             season=None)


async def outbox_row(repo, dedupe_key: str) -> dict:
    cur = await repo.conn.execute("SELECT * FROM outbox WHERE dedupe_key=?", (dedupe_key,))
    return dict(await cur.fetchone())


async def test_card_for_superseded_approval_is_skipped_and_marked_handled(settings, repo):
    core, owner = build(settings, repo)
    req = await new_request(repo, "d:1", "Nosferatu")
    body_old = {"title": "Nosferatu", "version": 1}
    old = await repo.create_approval(req.id, ApprovalKind.REQUEST, body_old, approvals.payload_hash(body_old),
                                     proposed_by="system", ttl_s=3600)
    await repo.enqueue_notification("telegram_card", f"card:{old}",
                                    {"token": old, "kind": "request", "body": body_old}, req.id)
    body_new = {"title": "Nosferatu", "version": 2}
    await repo.create_approval(req.id, ApprovalKind.REQUEST, body_new, approvals.payload_hash(body_new),
                                     proposed_by="system", ttl_s=3600)  # supersedes `old`
    assert (await repo.get_approval(old))["status"] == "superseded"

    worker = NotifierWorker(core, owner)
    assert await worker.drain_once() == 0  # nothing actually sent
    assert owner.cards == []
    assert (await outbox_row(repo, f"card:{old}"))["sent_at"] is not None  # retired, not retried forever
    assert (await outbox_row(repo, f"card:{old}"))["attempts"] == 1


async def test_card_for_pending_approval_is_sent_and_recorded(settings, repo):
    core, owner = build(settings, repo)
    req = await new_request(repo, "d:2", "Charade")
    body = {"title": "Charade"}
    token = await repo.create_approval(req.id, ApprovalKind.REQUEST, body, approvals.payload_hash(body),
                                       proposed_by="system", ttl_s=3600)
    await repo.enqueue_notification("telegram_card", f"card:{token}",
                                    {"token": token, "kind": "request", "body": body}, req.id)
    worker = NotifierWorker(core, owner)
    assert await worker.drain_once() == 1
    assert owner.cards == [(req.public_id, ApprovalKind.REQUEST, token)]
    assert (await repo.get(req.id)).telegram_message_id == 99
    assert (await outbox_row(repo, f"card:{token}"))["sent_at"] is not None


async def test_alert_is_delivered_with_its_request_and_other_channels_are_left_alone(settings, repo):
    core, owner = build(settings, repo)
    req = await new_request(repo, "d:3", "Detour")
    await repo.enqueue_notification("telegram_alert", "report:1", {"text": "no audio", "request_id": req.id}, req.id)
    await repo.enqueue_notification("discord_dm", "dm:1", {"text": "not ours"}, req.id)

    assert await NotifierWorker(core, owner).drain_once() == 1
    assert owner.alerts == [("no audio", req.public_id)]
    assert (await outbox_row(repo, "dm:1"))["sent_at"] is None


async def test_failed_delivery_is_retried_with_backoff(settings, repo):
    core, owner = build(settings, repo)
    owner.fail_alerts = True
    await repo.enqueue_notification("telegram_alert", "a:1", {"text": "hello"})
    worker = NotifierWorker(core, owner)
    assert await worker.drain_once() == 0
    row = await outbox_row(repo, "a:1")
    assert row["sent_at"] is None and row["attempts"] == 1
    assert row["next_attempt_at"] > row["created_at"]  # pushed into the future
    assert await repo.due_notifications() == []  # not due again yet


async def test_run_wakes_on_notify_and_stops_on_event(settings, repo):
    core, owner = build(settings, repo)
    worker = NotifierWorker(core, owner, interval_s=60.0)
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run(stop))
    await asyncio.sleep(0)
    await repo.enqueue_notification("telegram_alert", "a:2", {"text": "wake up"})
    core.wake.notify.set()
    for _ in range(300):
        if owner.alerts:
            break
        await asyncio.sleep(0.01)
    assert owner.alerts == [("wake up", None)]
    stop.set()
    await asyncio.wait_for(task, timeout=2)


# --- F-08: approval expiry, one-time reminders -------------------------------------------------

async def test_pending_approval_near_expiry_is_reminded_exactly_once(settings, repo):
    core, owner = build(settings, repo)
    req = await new_request(repo, "d:8a", "Charade")
    body = {"title": "Charade"}
    token = await repo.create_approval(req.id, ApprovalKind.REQUEST, body, approvals.payload_hash(body),
                                       proposed_by="system", ttl_s=6 * 3600)  # inside the 12 h window
    worker = NotifierWorker(core, owner)
    assert (await worker.housekeeping_once())["reminded"] == 1
    assert owner.cards == [(req.public_id, ApprovalKind.REQUEST, token)]
    assert await repo.kv_get(f"reminded:{token}") is not None

    assert (await worker.housekeeping_once())["reminded"] == 0  # marker set: no second card
    assert len(owner.cards) == 1


async def test_approval_far_from_expiry_is_not_reminded(settings, repo):
    core, owner = build(settings, repo)
    req = await new_request(repo, "d:8b", "Detour")
    body = {"title": "Detour"}
    token = await repo.create_approval(req.id, ApprovalKind.REQUEST, body, approvals.payload_hash(body),
                                       proposed_by="system", ttl_s=72 * 3600)
    assert (await NotifierWorker(core, owner).housekeeping_once())["reminded"] == 0
    assert owner.cards == []
    assert await repo.kv_get(f"reminded:{token}") is None


async def test_failed_reminder_is_not_marked_and_is_retried_next_pass(settings, repo):
    core, owner = build(settings, repo)
    req = await new_request(repo, "d:8c", "Nosferatu")
    body = {"title": "Nosferatu"}
    token = await repo.create_approval(req.id, ApprovalKind.REQUEST, body, approvals.payload_hash(body),
                                       proposed_by="system", ttl_s=3600)
    worker = NotifierWorker(core, owner)
    owner.fail_cards = True
    assert (await worker.housekeeping_once())["reminded"] == 0
    assert await repo.kv_get(f"reminded:{token}") is None
    owner.fail_cards = False
    assert (await worker.housekeeping_once())["reminded"] == 1


async def test_expired_approvals_are_marked_and_owner_gets_one_alert_listing_requests(settings, repo):
    core, owner = build(settings, repo)
    r1 = await new_request(repo, "d:8d", "Charade")
    r2 = await new_request(repo, "d:8e", "Detour")
    for req in (r1, r2):
        body = {"title": req.title}
        await repo.create_approval(req.id, ApprovalKind.REQUEST, body, approvals.payload_hash(body),
                                   proposed_by="system", ttl_s=-60)  # already past its expiry
    worker = NotifierWorker(core, owner)
    counts = await worker.housekeeping_once()
    assert counts["expired"] == 2
    assert owner.alerts == [(f"{r1.public_id}, {r2.public_id} approvals expired — use /pending or /cancel", None)]
    cur = await repo.conn.execute("SELECT status FROM approvals")
    assert {r["status"] for r in await cur.fetchall()} == {"expired"}
    assert (await worker.housekeeping_once())["expired"] == 0  # nothing left to expire, no second alert
    assert len(owner.alerts) == 1


async def test_single_expired_approval_alert_uses_singular_wording(settings, repo):
    core, owner = build(settings, repo)
    req = await new_request(repo, "d:8f", "Charade")
    body = {"title": "Charade"}
    await repo.create_approval(req.id, ApprovalKind.REQUEST, body, approvals.payload_hash(body),
                               proposed_by="system", ttl_s=-60)
    await NotifierWorker(core, owner).housekeeping_once()
    assert owner.alerts == [(f"{req.public_id} approval expired — use /pending or /cancel", None)]


async def test_expiry_alert_that_cannot_be_sent_is_deferred_to_the_outbox(settings, repo):
    core, owner = build(settings, repo)
    req = await new_request(repo, "d:8g", "Charade")
    body = {"title": "Charade"}
    await repo.create_approval(req.id, ApprovalKind.REQUEST, body, approvals.payload_hash(body),
                               proposed_by="system", ttl_s=-60)
    owner.fail_alerts = True
    await NotifierWorker(core, owner).housekeeping_once()
    rows = await repo.due_notifications(channels=("telegram_alert",))
    assert len(rows) == 1 and "approval expired" in rows[0]["payload"]
    owner.fail_alerts = False
    assert await NotifierWorker(core, owner).drain_once() == 1
    assert owner.alerts[-1][0].startswith(f"{req.public_id} approval expired")


async def test_one_failing_housekeeping_step_does_not_block_the_others(settings, repo, monkeypatch):
    core, owner = build(settings, repo)
    req = await new_request(repo, "d:8h", "Nosferatu")
    body = {"title": "Nosferatu"}
    await repo.create_approval(req.id, ApprovalKind.REQUEST, body, approvals.payload_hash(body),
                               proposed_by="system", ttl_s=6 * 3600)

    async def boom(*a, **kw):
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(repo, "expire_approvals", boom)
    counts = await NotifierWorker(core, owner).housekeeping_once()
    assert counts["expired"] == 0 and counts["reminded"] == 1


async def test_housekeeping_runs_at_most_every_five_minutes(settings, repo):
    core, owner = build(settings, repo)
    worker = NotifierWorker(core, owner, housekeeping_every_s=300.0)
    runs = []

    async def fake_once():
        runs.append(1)
        return {}

    worker.housekeeping_once = fake_once
    await worker._maybe_housekeeping()
    await worker._maybe_housekeeping()
    assert runs == [1]


# --- F-08: retention (Repo.prune) at most once a day ------------------------------------------

async def test_prune_runs_at_most_once_a_day_and_is_recorded_in_kv(settings, repo):
    core, owner = build(settings, repo)
    calls = []
    real_prune = repo.prune

    async def counting_prune(*a, **kw):
        calls.append(1)
        return await real_prune(*a, **kw)

    repo.prune = counting_prune
    worker = NotifierWorker(core, owner)
    await worker.housekeeping_once()
    assert calls == [1]
    assert await repo.kv_get("last_prune") is not None
    await worker.housekeeping_once()
    assert calls == [1]  # within the day: skipped


# --- F-09: abandoned outbox rows ----------------------------------------------------------------

async def set_attempts(repo, dedupe_key: str, n: int) -> None:
    await repo.conn.execute("UPDATE outbox SET attempts=? WHERE dedupe_key=?", (n, dedupe_key))


async def test_final_attempt_failure_alerts_owner_once_in_plain_text(settings, repo, caplog):
    core, owner = build(settings, repo)
    await repo.enqueue_notification("telegram_alert", "a:final", {"text": "hermes says hi"})
    await set_attempts(repo, "a:final", 7)  # this send is the last one the outbox will make
    owner.fail_alerts = True
    worker = NotifierWorker(core, owner)
    with caplog.at_level("ERROR"):
        assert await worker.drain_once() == 0
    row = await outbox_row(repo, "a:final")
    assert row["attempts"] == 8 and row["sent_at"] is None  # abandoned: never picked again
    assert len(owner.plain) == 1
    assert "after 8 attempts" in owner.plain[0] and "hermes says hi" in owner.plain[0]
    assert any(r.levelname == "ERROR" and "abandoned" in r.getMessage() for r in caplog.records)
    assert await worker.drain_once() == 0
    assert len(owner.plain) == 1  # not re-alerted


async def test_abandoned_approval_card_alert_points_to_pending(settings, repo):
    core, owner = build(settings, repo)
    req = await new_request(repo, "d:9a", "Nosferatu")
    body = {"title": "Nosferatu"}
    token = await repo.create_approval(req.id, ApprovalKind.REQUEST, body, approvals.payload_hash(body),
                                       proposed_by="system", ttl_s=3600)
    await repo.enqueue_notification("telegram_card", f"card:{token}",
                                    {"token": token, "kind": "request", "body": body}, req.id)
    await set_attempts(repo, f"card:{token}", 7)
    owner.fail_cards = True
    owner.fail_plain = False
    await NotifierWorker(core, owner).drain_once()
    assert len(owner.plain) == 1
    assert "/pending" in owner.plain[0] and req.public_id in owner.plain[0]


async def test_earlier_failures_do_not_trigger_the_abandoned_alert(settings, repo):
    core, owner = build(settings, repo)
    await repo.enqueue_notification("telegram_alert", "a:early", {"text": "x"})
    await set_attempts(repo, "a:early", 6)
    owner.fail_alerts = True
    await NotifierWorker(core, owner).drain_once()
    assert owner.plain == []
    assert (await outbox_row(repo, "a:early"))["attempts"] == 7


async def test_abandoned_alert_that_also_fails_is_logged_not_raised(settings, repo, caplog):
    core, owner = build(settings, repo)
    await repo.enqueue_notification("telegram_alert", "a:dead", {"text": "x"})
    await set_attempts(repo, "a:dead", 7)
    owner.fail_alerts = True
    owner.fail_plain = True
    with caplog.at_level("ERROR"):
        assert await NotifierWorker(core, owner).drain_once() == 0
    assert owner.plain == []
    assert any("could not be sent either" in r.getMessage() for r in caplog.records)
