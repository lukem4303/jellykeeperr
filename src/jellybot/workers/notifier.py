"""Outbox delivery for owner notifications (retry with backoff lives in `Repo.mark_notification`).

Channels handled here:

* ``telegram_card``  payload ``{"token", "kind", "body"}`` (enqueued by `Core` when a card
  could not be sent). Re-sent only while the approval is still PENDING and unexpired; the
  bound proposal stored on the approval row is the source of truth for the card body.
* ``telegram_alert`` payload ``{"text", "request_id"?}`` (internal request id).

Housekeeping (runs at most every 5 minutes inside the loop, see `housekeeping_once`):

* expired approvals are marked EXPIRED and the owner gets one alert listing the requests;
* a PENDING approval within 12 h of expiry has its card re-sent once (kv ``reminded:<token>``);
* retention (`Repo.prune`, 90 days) runs at most once a day (kv ``last_prune``).

An outbox row whose final attempt fails is abandoned by the outbox; the owner gets one plain
text alert for it (F-09), and `/pending` re-sends the approval card from the approvals table.

Other channels are left untouched for their own consumers.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time

from ..core import Core, OwnerNotifier
from ..models import TERMINAL_STATES, ApprovalKind, ApprovalStatus

log = logging.getLogger(__name__)

CHANNELS = frozenset({"telegram_card", "telegram_alert"})
MAX_ATTEMPTS = 8  # db.due_notifications stops picking rows once attempts reaches this
FINAL_ATTEMPT = MAX_ATTEMPTS - 1  # attempts value of the last try (a failure here abandons the row)
HOUSEKEEPING_EVERY_S = 300.0
REMINDER_WINDOW_S = 12 * 3600
PRUNE_EVERY_S = 86400.0


class NotifierWorker:
    def __init__(self, core: Core, telegram: OwnerNotifier, *, interval_s: float = 30.0, batch: int = 50,
                 housekeeping_every_s: float = HOUSEKEEPING_EVERY_S):
        self.core = core
        self.telegram = telegram
        self.interval_s = interval_s
        self.batch = batch
        self.housekeeping_every_s = housekeeping_every_s
        self._last_housekeeping: float | None = None  # time.monotonic() of the last run

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self.core.wake.notify.clear()  # clear before draining so a wake during the drain is not lost
            try:
                await self.drain_once()
            except Exception:
                log.exception("notifier drain failed")
            await self._maybe_housekeeping()
            await self._wait(stop)

    async def _maybe_housekeeping(self) -> None:
        now = time.monotonic()
        if self._last_housekeeping is not None and now - self._last_housekeeping < self.housekeeping_every_s:
            return
        self._last_housekeeping = now
        try:
            await self.housekeeping_once()
        except Exception:
            log.exception("notifier housekeeping failed")

    async def _wait(self, stop: asyncio.Event) -> None:
        waiters = [asyncio.ensure_future(stop.wait()), asyncio.ensure_future(self.core.wake.notify.wait())]
        try:
            await asyncio.wait(waiters, timeout=self.interval_s, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in waiters:
                t.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)

    async def drain_once(self) -> int:
        """Deliver due notifications once. Returns how many were actually sent."""
        repo = self.core.repo
        sent = 0
        for row in await repo.due_notifications(limit=self.batch, channels=("telegram_card", "telegram_alert")):
            if row["channel"] not in CHANNELS:
                continue
            final_attempt = int(row["attempts"]) >= FINAL_ATTEMPT
            try:
                delivered = await self._deliver(row)
            except Exception as e:  # noqa: BLE001 - retried with backoff by the outbox
                log.warning("outbox %s (%s) failed: %s", row["id"], row["channel"], type(e).__name__)
                await repo.mark_notification(row["id"], sent=False)
                if final_attempt:
                    await self._report_abandoned(row, e)
                continue
            await repo.mark_notification(row["id"], sent=True)  # delivered or obsolete: retire it
            sent += int(delivered)
        return sent

    async def _report_abandoned(self, row: dict, err: BaseException) -> None:
        """The final attempt failed: the outbox will never retry this row. Tell the owner once, in plain text."""
        log.error("outbox %s (%s) abandoned after %d attempts: %s", row["id"], row["channel"], MAX_ATTEMPTS,
                  type(err).__name__)
        text = (f"Jellykeeperr could not deliver a {row['channel']} notification (outbox #{row['id']}) "
                f"after {MAX_ATTEMPTS} attempts.")
        if row["channel"] == "telegram_card":
            text += " The approval is still open: use /pending to re-send its card."
        else:
            try:
                text += " Content: " + str(json.loads(row["payload"]).get("text", ""))[:200]
            except (ValueError, AttributeError):
                pass
        if row.get("request_id"):
            try:
                req = await self.core.repo.get(row["request_id"])
            except Exception:  # noqa: BLE001 - the request label is optional
                req = None
            if req is not None:
                text += f" Request {req.public_id}."
        try:
            send_plain = getattr(self.telegram, "send_plain_alert", None)
            if send_plain is not None:
                await send_plain(text)
            else:
                await self.telegram.send_alert(text)
        except Exception as e:  # noqa: BLE001 - best effort: the error log above is the fallback record
            log.error("abandoned-outbox alert for %s could not be sent either: %s", row["id"], type(e).__name__)

    # --- housekeeping -------------------------------------------------------------------------
    async def housekeeping_once(self) -> dict[str, int]:
        """Expiry, one-time reminders and retention. Each step is isolated so one failure cannot block the rest."""
        return {
            "expired": await self._step("expire", self._expire_approvals),
            "reminded": await self._step("remind", self._remind_expiring),
            "pruned": await self._step("prune", self._prune_if_due),
        }

    async def _step(self, name: str, fn) -> int:
        try:
            return await fn()
        except Exception:
            log.exception("notifier housekeeping step %s failed", name)
            return 0

    async def _alert(self, text: str, dedupe_key: str) -> None:
        try:
            await self.telegram.send_alert(text)
        except Exception as e:  # noqa: BLE001 - keep the alert in the outbox for a later try
            log.warning("owner alert deferred to the outbox: %s", type(e).__name__)
            await self.core.repo.enqueue_notification("telegram_alert", dedupe_key, {"text": text})
            self.core.wake.notify.set()

    async def _expire_approvals(self) -> int:
        repo = self.core.repo
        rows = await repo.expire_approvals()  # PENDING past expires_at -> EXPIRED (audited in db.py)
        if not rows:
            return 0
        ids: list[str] = []
        for r in rows:
            req = await repo.get(r["request_id"])
            if req is not None and req.public_id not in ids:
                ids.append(req.public_id)
        if ids:
            noun = "approval expired" if len(ids) == 1 else "approvals expired"
            text = f"{', '.join(ids)} {noun} — use /pending or /cancel"
            key = "expired:" + hashlib.sha256("|".join(sorted(r["token"] for r in rows)).encode()).hexdigest()[:16]
            await self._alert(text, key)
        return len(rows)

    async def _remind_expiring(self) -> int:
        repo = self.core.repo
        now = time.time()
        sent = 0
        for appr in await repo.pending_approvals():  # PENDING and not yet expired
            if appr["expires_at"] - now > REMINDER_WINDOW_S:
                continue
            token = appr["token"]
            if await repo.kv_get(f"reminded:{token}") is not None:
                continue
            req = await repo.get(appr["request_id"])
            if req is None or req.state_enum in TERMINAL_STATES:
                continue
            kind = ApprovalKind(appr["kind"])
            try:
                msg_id = await self.telegram.send_approval_card(req, kind, token, json.loads(appr["payload"]))
            except Exception as e:  # noqa: BLE001 - not marked, so the next housekeeping pass retries
                log.warning("reminder card for %s failed: %s", req.public_id, type(e).__name__)
                continue
            if msg_id and kind is ApprovalKind.REQUEST:
                await repo.update_fields(req.id, telegram_message_id=msg_id)
            await repo.kv_set(f"reminded:{token}", str(now))  # once per approval
            sent += 1
        return sent

    async def _prune_if_due(self) -> int:
        repo = self.core.repo
        now = time.time()
        last = await repo.kv_get("last_prune")
        try:
            if last is not None and now - float(last) < PRUNE_EVERY_S:
                return 0
        except ValueError:
            pass
        counts = await repo.prune()
        await repo.kv_set("last_prune", str(now))
        log.info("retention prune removed rows: %s", counts)
        return sum(counts.values())

    # --- delivery -----------------------------------------------------------------------------
    async def _deliver(self, row: dict) -> bool:
        payload = json.loads(row["payload"])
        if row["channel"] == "telegram_card":
            return await self._deliver_card(payload)
        rid = payload.get("request_id") or row.get("request_id")
        req = await self.core.repo.get(int(rid)) if rid else None
        await self.telegram.send_alert(str(payload.get("text", "")), request=req)
        return True

    async def _deliver_card(self, payload: dict) -> bool:
        repo = self.core.repo
        token = str(payload.get("token", ""))
        appr = await repo.get_approval(token) if token else None
        if appr is None or appr["status"] != ApprovalStatus.PENDING.value or appr["expires_at"] <= time.time():
            log.info("skipping card %s: approval no longer pending", token)
            return False
        req = await repo.get(appr["request_id"])
        if req is None:
            return False
        kind = ApprovalKind(appr["kind"])
        msg_id = await self.telegram.send_approval_card(req, kind, token, json.loads(appr["payload"]))
        if msg_id and kind is ApprovalKind.REQUEST:
            await repo.update_fields(req.id, telegram_message_id=msg_id)
        return True
