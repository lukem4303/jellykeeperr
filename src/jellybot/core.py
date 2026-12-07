"""Application core: the single entry point bots, the private API and workers use.

Bots never touch the DB or media services directly. They call `Core` methods,
which validate, authorize, persist and audit. Ownership boundaries:

* core.py / db.py / state_machine.py / policy.py / approvals.py  -> lead architect
* services/*                                                      -> media + subtitle engineers
* workers/*                                                       -> backend + media engineers
* bots/discord_bot.py                                             -> discord engineer
* bots/telegram_bot.py                                            -> telegram engineer
* dispatcher/*, api/*, hermes_skill/*                             -> hermes engineer
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from . import approvals
from .config import Settings
from .db import DuplicateRequest, Repo, RequestRow, StaleState
from .dispatcher.events import emit
from .indexers import (
    INDEXER_TASK,
    REFUSED_MESSAGE,
    down_alert_text,
    healed_alert_text,
)
from .models import (
    ApprovalKind,
    ApprovalStatus,
    Availability,
    EventCode,
    MediaType,
    RequestSource,
    Severity,
)
from .models import (
    RequestState as S,
)
from .sanitize import clean_user_text
from .state_machine import IllegalTransition, is_cancellable

if TYPE_CHECKING:
    from .indexers import IndexerCheck, IndexerGuard

log = logging.getLogger(__name__)

OFFLINE_MESSAGE = "Jellykeeperr is currently offline. Please try again later."
YEAR_REQUIRED_MESSAGE = ("Please include the release year (for shows: the year it first aired), "
                         "e.g. /jellyadd title:Nosferatu year:1922 type:movie or title:Flash Gordon year:1954 type:tv season:s01")
TV_SEASON_MESSAGE = "Please include the season, e.g. season:s01"
SEASON_FORMAT_MESSAGE = "Please give the season as s01, S1, season 1 or 1."
EPISODE_FORMAT_MESSAGE = "Please give the episode as a number, e.g. episode:5 or episode:e05."
EPISODE_NEEDS_SEASON_MESSAGE = "Please include the season too, e.g. season:s01 episode:5"
EPISODE_CONFLICT_MESSAGE = "Please give the episode once: either season:s01e05 or episode:5, not two different ones."
VPN_INTAKE_MESSAGE = "Downloads are paused right now (VPN not live). Please try again later."
VPN_INTAKE_ALERT_KEY = "vpn_intake_alert_at"
PROPOSAL_KINDS = (ApprovalKind.REQUEST, ApprovalKind.EXCEPTION, ApprovalKind.ALTERNATIVE)
_SEASON = re.compile(r"^\s*(?:s|season\s*)?0*(\d{1,3})\s*$", re.IGNORECASE)
_SEASON_EPISODE = re.compile(r"^\s*(?:s|season\s*)?0*(\d{1,3})\s*[ex]\s*0*(\d{1,3})\s*$", re.IGNORECASE)
_EPISODE = re.compile(r"^\s*(?:e|episode\s*)?0*(\d{1,3})\s*$", re.IGNORECASE)


def parse_season(value: object) -> int | None:
    """Shared season parser (Discord, Hermes API, dashboard): 's01', 'S1', 'season 1', '1' or an int.

    None when no season was given. Raises ValueError for anything that is not a season number.
    """
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    text = str(value).strip()
    if not text:
        return None
    m = _SEASON.match(text)
    if not m:
        raise ValueError(text)
    return int(m.group(1))


def parse_episode(value: object) -> int | None:
    """Episode number: 5, '5', 'e05', 'E5' (or 'episode 5'). None when not given.

    Raises ValueError for anything else, and for episode 0 (episodes start at 1).
    """
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        number = value
    else:
        text = str(value).strip()
        if not text:
            return None
        m = _EPISODE.match(text)
        if not m:
            raise ValueError(text)
        number = int(m.group(1))
    if not 1 <= number <= 999:
        raise ValueError(str(value))
    return number


def parse_season_episode(season: object, episode: object) -> tuple[int | None, int | None]:
    """TV season and optional single episode (docs/REQUEST_FLOW.md section 8).

    The season field may carry the episode too: 's01e05', 'S1E5' or '1x05'. The separate episode option accepts
    '5', 'e05' or 'E5'. Episode without a season is refused. Raises ValueError(<message for the user>) on bad input.
    """
    season_no: int | None = None
    episode_no = _parse_episode_option(episode)
    combined: int | None = None
    if isinstance(season, str) and (m := _SEASON_EPISODE.match(season)):
        season_no = int(m.group(1))
        combined = int(m.group(2))
        if not 1 <= combined <= 999:
            raise ValueError(EPISODE_FORMAT_MESSAGE)
    else:
        try:
            season_no = parse_season(season)
        except ValueError:
            raise ValueError(SEASON_FORMAT_MESSAGE) from None
    if combined is not None:
        if episode_no is not None and episode_no != combined:
            raise ValueError(EPISODE_CONFLICT_MESSAGE)
        episode_no = combined
    if episode_no is not None and season_no is None:
        raise ValueError(EPISODE_NEEDS_SEASON_MESSAGE)
    return season_no, episode_no


def _parse_episode_option(episode: object) -> int | None:
    try:
        return parse_episode(episode)
    except ValueError:
        raise ValueError(EPISODE_FORMAT_MESSAGE) from None


async def supersede_proposals(repo: Repo, request_id: int) -> None:
    """Withdraw every pending owner proposal of a request (cards and the Find-another siblings)."""
    for kind in PROPOSAL_KINDS:
        await repo.supersede_pending(request_id, kind)


# --- ports implemented elsewhere ------------------------------------------------

class OwnerNotifier(Protocol):
    """Implemented by bots/telegram_bot.py."""

    async def send_approval_card(self, req: RequestRow, kind: ApprovalKind, token: str, body: dict) -> int | None: ...
    async def send_alert(self, text: str, *, request: RequestRow | None = None) -> None: ...
    async def send_plain_alert(self, text: str) -> None:
        """Plain-text fallback (no HTML) used when formatted delivery keeps failing."""
        ...


class UserNotifier(Protocol):
    """Implemented by bots/discord_bot.py."""

    async def update_status(self, req: RequestRow) -> None: ...
    async def notify_requester(self, req: RequestRow, text: str) -> None: ...


class VpnChecker(Protocol):
    """Implemented by vpn.VpnMonitor. Optional: when absent or not configured, intake is not VPN-gated."""

    @property
    def configured(self) -> bool: ...
    async def check(self, label: str = "") -> Any: ...


class AvailabilitySource(Protocol):
    """Implemented by workers/health.py."""

    @property
    def state(self) -> Availability: ...
    def summary(self) -> dict: ...


class ProposalTampered(Exception):
    """Stored approval payload no longer matches its hash."""


@dataclass(slots=True)
class SubmitResult:
    ok: bool
    message: str
    request: RequestRow | None = None


@dataclass(slots=True)
class Wakeups:
    """Workers await these to react immediately instead of waiting a poll interval."""

    pipeline: asyncio.Event = field(default_factory=asyncio.Event)
    notify: asyncio.Event = field(default_factory=asyncio.Event)
    dispatch: asyncio.Event = field(default_factory=asyncio.Event)


class Core:
    def __init__(self, settings: Settings, repo: Repo, availability: AvailabilitySource):
        self.s = settings
        self.repo = repo
        self.availability = availability
        self.owner: OwnerNotifier | None = None
        self.users: UserNotifier | None = None
        self.vpn: VpnChecker | None = None  # set by wiring; checked at intake
        self.indexers: IndexerGuard | None = None  # set by wiring; checked at intake and by the pipeline
        self.wake = Wakeups()
        self._callback_secret: bytes = b""

    def set_callback_secret(self, secret: bytes) -> None:
        self._callback_secret = secret

    @property
    def callback_secret(self) -> bytes:
        return self._callback_secret

    # --- submission ---------------------------------------------------------------
    @property
    def accepting_requests(self) -> bool:
        """New requests need the AI layer only when JELLYBOT_AI_REQUIRED_FOR_REQUESTS is on."""
        return not self.s.ai_required_for_requests or self.availability.state.accepts_new_requests

    async def submit_request(
        self, *, source: RequestSource, idempotency_key: str, requester_id: str, requester_name: str,
        media_type: MediaType, title: str, year: int | None, season: int | str | None,
        enforce_availability: bool = True, episode: int | str | None = None,
    ) -> SubmitResult:
        """Validate + persist. Read-only from here on: the pipeline searches, the owner approves, then (and only
        then) the media stack is written. No owner card is sent at submit."""
        if enforce_availability and not self.accepting_requests:
            return SubmitResult(False, OFFLINE_MESSAGE)
        title = clean_user_text(title)
        if not title:
            return SubmitResult(False, "Please provide a title.")
        if year is None:
            return SubmitResult(False, YEAR_REQUIRED_MESSAGE)
        if not (1888 <= year <= 2100):
            return SubmitResult(False, "Please provide a valid release year.")
        if media_type is MediaType.TV:
            try:
                season_no, episode_no = parse_season_episode(season, episode)
            except ValueError as e:
                return SubmitResult(False, str(e))
            if season_no is None:
                return SubmitResult(False, TV_SEASON_MESSAGE)
            if not (0 <= season_no <= 200):
                return SubmitResult(False, "Please provide a valid season number.")
            season, episode = season_no, episode_no
        else:  # movies: season and episode are ignored
            season = episode = None
        if source is RequestSource.DISCORD:
            active = await self.repo.list_active_for(source, requester_id)
            if len(active) >= self.s.user_active_request_limit:
                return SubmitResult(False, f"You already have {len(active)} active requests. "
                                           "Please wait for some to finish.")
        if await self._vpn_refuses_intake(idempotency_key):
            return SubmitResult(False, VPN_INTAKE_MESSAGE)
        check: IndexerCheck | None = None
        if self.indexers is not None:
            check = await self.indexers.ensure(media_type, label=idempotency_key)
            if not check.ok:
                await self._indexers_refuse(check)
                return SubmitResult(False, REFUSED_MESSAGE)
        try:
            req = await self.repo.create(
                source=source, idempotency_key=idempotency_key, requester_id=requester_id,
                requester_name=clean_user_text(requester_name, limit=64), media_type=media_type,
                title=title, year=year, season=season, episode=episode,
            )
        except DuplicateRequest as d:
            return SubmitResult(False, f"This is already requested ({d.existing.public_id}, "
                                       f"{d.existing.state.replace('_', ' ')}).", d.existing)
        if check is not None and check.healed:
            await self._send_owner_text(healed_alert_text(check, req.public_id))
        self.wake.pipeline.set()
        return SubmitResult(True, f"Request {req.public_id} submitted; searching for a release.", req)

    async def _vpn_refuses_intake(self, label: str) -> bool:
        """VPN gate at intake (only when the monitor is configured). One owner alert per cooldown."""
        vpn = self.vpn
        if vpn is None or not vpn.configured:
            return False
        status = await vpn.check(label=label)
        if status.ok:
            return False
        reason = "; ".join(status.reasons) or "VPN check failed"
        await self.repo.audit("system", "vpn.intake_refused", None, {"reason": reason})
        last = await self.repo.kv_get(VPN_INTAKE_ALERT_KEY)
        now = time.time()
        if last and now - float(last) < self.s.event_cooldown_s:
            return True
        await self.repo.kv_set(VPN_INTAKE_ALERT_KEY, str(now))
        if self.owner is not None:
            try:
                await self.owner.send_alert(f"New request refused: downloads paused, VPN check failed ({reason}).")
            except Exception:
                log.exception("VPN intake alert failed")
        return True

    async def _indexers_refuse(self, check: IndexerCheck) -> None:
        """Intake refused because every indexer of the target *arr is down (and Test All did not fix it).

        Always audited. An unreachable *arr is not an indexer outage (the health monitor reports it), so it
        gets no event and no alert. Otherwise: SERVICE_UNREACHABLE event (Hermes explains it) and one owner alert
        per cooldown per service (IndexerGuard.claim_alert).
        """
        await self.repo.audit("system", "indexers.intake_refused", None,
                              {"service": check.service, "failing": check.failing[:10], "message": check.message})
        if check.unreachable:
            return
        eid = await emit(
            self.repo, code=EventCode.SERVICE_UNREACHABLE, severity=Severity.ERROR, request=None,
            diagnostics={"service": check.service, "failing": check.failing,
                         "healed_attempted": check.heal_attempted},
            task=INDEXER_TASK, cooldown_s=self.s.event_cooldown_s, detail_key=f"{check.service}_indexers",
            error_code="indexers_unavailable", error_message=check.message,
        )
        if eid:
            self.wake.dispatch.set()
        if self.indexers is not None and await self.indexers.claim_alert(check.service):
            await self._send_owner_text(down_alert_text(check))

    async def _send_owner_text(self, text: str) -> None:
        if self.owner is None:
            log.warning("owner alert (no notifier): %s", text)
            return
        try:
            await self.owner.send_alert(text)
        except Exception:
            log.exception("owner alert failed")

    async def propose(self, req: RequestRow, kind: ApprovalKind, body: dict, *, proposed_by: str,
                      supersede: bool = True) -> str:
        """Used by workers (proposed release, exceptions, identity choice) and Hermes (via API) to ask the owner.

        supersede=False creates a sibling option alongside other pending ones of the same kind.
        """
        token = await self.create_approval_quietly(req, kind, body, proposed_by=proposed_by, supersede=supersede)
        await self._notify_owner_card(req, kind, token, {**body, "request_id": req.public_id, "kind": kind.value})
        return token

    async def create_approval_quietly(self, req: RequestRow, kind: ApprovalKind, body: dict, *, proposed_by: str,
                                      supersede: bool = True) -> str:
        """Create a pending approval without sending its own card (it is shown inside another card)."""
        body = {**body, "request_id": req.public_id, "kind": kind.value}
        return await self.repo.create_approval(
            req.id, kind, body, approvals.payload_hash(body), proposed_by=proposed_by,
            ttl_s=self.s.approval_ttl_hours * 3600, supersede=supersede,
        )

    # --- owner decisions (Telegram only) -----------------------------------------
    async def decide(self, *, callback_data: str, user_id: int | None, chat_id: int | None) -> str:
        """Authorize + bind + single-use decide. Returns a short owner-facing result."""
        if not approvals.is_owner(user_id, chat_id, owner_user_id=self.s.telegram_owner_user_id,
                                  owner_chat_id=self.s.telegram_owner_chat_id):
            await self.repo.audit(f"telegram:{user_id}", "approval.denied_not_owner", None, {"chat": chat_id})
            return "Not authorized."
        cb = approvals.decode_callback(self._callback_secret, callback_data)
        if cb is None:
            await self.repo.audit(f"owner:{user_id}", "approval.bad_callback", None)
            return "Invalid or tampered action."
        decision = ApprovalStatus.APPROVED if cb.action == "ok" else ApprovalStatus.REJECTED
        from .db import ApprovalNotPending  # local import keeps module graph flat

        actor = f"owner:{user_id}"
        try:
            # The approval CAS and the request transition commit together (or not at all),
            # so a crash in between cannot strand a request with a consumed approval.
            async with self.repo.tx():
                appr = await self.repo.decide_approval(cb.token, decision, decided_by=actor)
                if approvals.payload_hash(json.loads(appr["payload"])) != appr["payload_hash"]:
                    raise ProposalTampered(appr["token"])
                message, req, changed = await self._apply_decision(appr, decision, actor=actor)
        except ApprovalNotPending as e:
            a = e.approval or {}
            status = a.get("status", "unknown")
            if status == ApprovalStatus.PENDING.value and a.get("expires_at", 0) <= time.time():
                status = "expired"
            return f"This action is no longer valid ({status})."
        except ProposalTampered:
            log.error("approval payload hash mismatch; decision refused")
            await self.repo.audit(actor, "approval.hash_mismatch", None)
            return "This action failed an integrity check and was ignored."
        if changed:
            self.wake.pipeline.set()
            await self._notify_user(req)
        return message

    async def _apply_decision(self, appr: dict, decision: ApprovalStatus, *,
                              actor: str) -> tuple[str, RequestRow, bool]:
        """DB side of a decision; runs inside the caller's transaction. No notifications here.

        Returns (owner message, request row, whether workers/users should be told).
        """
        req = await self.repo.get(appr["request_id"])
        assert req
        kind = ApprovalKind(appr["kind"])
        payload = json.loads(appr["payload"])
        rejected = decision is ApprovalStatus.REJECTED
        try:
            if kind is ApprovalKind.REQUEST:
                if rejected:
                    req = await self.repo.transition(req.id, S.REJECTED, actor=actor, expect=S.AWAITING_APPROVAL)
                    await supersede_proposals(self.repo, req.id)
                else:
                    req = await self._approve_release(req, appr, actor=actor, expect=S.AWAITING_APPROVAL)
            elif kind is ApprovalKind.IDENTITY:
                if rejected:
                    req = await self.repo.transition(req.id, S.REJECTED, actor=actor, expect=S.AWAITING_IDENTITY)
                else:
                    ident = payload["identity"]
                    req = await self.repo.transition(
                        req.id, S.SEARCHING, actor=actor, expect=S.AWAITING_IDENTITY,
                        tmdb_id=ident.get("tmdb_id"), tvdb_id=ident.get("tvdb_id"),
                        canonical_title=ident.get("title"), year=ident.get("year") or req.year,
                    )
            elif kind is ApprovalKind.EXCEPTION:
                if rejected:
                    # Owner declined the near-miss: request stays waiting for another option
                    # (find alternative / reject request) rather than silently failing.
                    return f"Exception declined for {req.public_id}.", req, False
                req = await self._approve_release(req, appr, actor=actor, expect=S.AWAITING_EXCEPTION)
                await self.repo.audit(actor, "exception.approved", req.id,
                                      {"guid": (payload.get("release") or {}).get("guid")})
            elif kind is ApprovalKind.CANCEL:
                if not rejected:
                    if not is_cancellable(req.state_enum):
                        return f"{req.public_id} can no longer be cancelled ({req.state}).", req, False
                    # CAS on the state that was checked: a concurrent pipeline move is detected.
                    req = await self.repo.transition(req.id, S.CANCELLED, actor=actor, expect=req.state_enum)
            elif kind in (ApprovalKind.RETRY, ApprovalKind.ALTERNATIVE) and not rejected:
                await self.repo.audit(actor, f"{kind.value}.approved", req.id)
        except (StaleState, IllegalTransition) as e:
            log.info("decision on stale request %s: %s", req.public_id, e)
            return f"{req.public_id} changed since this was sent; action ignored.", req, False
        verb = "Rejected" if rejected else "Approved"
        return f"{verb}: {kind.value} for {req.public_id}.", req, True

    async def _approve_release(self, req: RequestRow, appr: dict, *, actor: str, expect: S) -> RequestRow:
        """Owner approved one exact release: record it for GRABBING and move there (the only way into GRABBING).

        The approved payload is stored in kv `approved_release:<id>`; the pipeline grabs exactly that release.
        Sibling proposals are withdrawn. Runs inside the decision transaction.
        """
        req = await self.repo.transition(req.id, S.GRABBING, actor=actor, expect=expect)
        await self.repo.kv_set(f"approved_release:{req.id}", appr["payload"])
        await supersede_proposals(self.repo, req.id)
        return req

    # --- owner commands (deterministic, work offline) -------------------------------
    async def owner_request_cancel(self, public_id: str) -> str:
        req = await self.repo.get_by_public_id(public_id)
        if not req:
            return "Unknown request."
        if not is_cancellable(req.state_enum):
            return f"{req.public_id} cannot be cancelled ({req.state})."
        await self.propose(req, ApprovalKind.CANCEL, {"action": "cancel", "state": req.state}, proposed_by="owner")
        return f"Confirm cancellation of {req.public_id} with the buttons above."

    # --- read models --------------------------------------------------------------
    async def user_requests(self, source: RequestSource, requester_id: str) -> list[RequestRow]:
        return await self.repo.list_active_for(source, requester_id)

    async def get_request(self, public_id: str) -> RequestRow | None:
        return await self.repo.get_by_public_id(public_id)

    async def changed(self, req: RequestRow) -> None:
        """Workers call this after every transition/progress update (Discord edit is throttled there)."""
        await self._notify_user(req)

    # --- helpers --------------------------------------------------------------------
    async def _notify_owner_card(self, req: RequestRow, kind: ApprovalKind, token: str, body: dict) -> None:
        if self.owner is None:
            log.warning("no owner notifier; approval %s for %s pending", token, req.public_id)
            return
        try:
            msg_id = await self.owner.send_approval_card(req, kind, token, body)
            if msg_id and kind is ApprovalKind.REQUEST:
                await self.repo.update_fields(req.id, telegram_message_id=msg_id)
        except Exception:
            log.exception("failed to send approval card for %s; will be resent by outbox", req.public_id)
            await self.repo.enqueue_notification("telegram_card", f"card:{token}",
                                                 {"token": token, "kind": kind.value, "body": body}, req.id)
            self.wake.notify.set()

    async def _notify_user(self, req: RequestRow) -> None:
        if self.users is None or req.source != RequestSource.DISCORD.value:
            return
        try:
            await self.users.update_status(req)
        except Exception:
            log.exception("discord status update failed for %s", req.public_id)
