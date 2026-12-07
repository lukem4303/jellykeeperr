"""Telegram owner bot: approval cards, owner commands, Hermes chat relay. `core.OwnerNotifier` implementation.

Security rules (doc §4.5):
* Every update is checked with `approvals.is_owner` (numeric user id AND private chat id).
  Anyone else gets no reply at all; the attempt is audited (rate-limited per user).
* Approvals only happen through `core.decide` with HMAC-bound, single-use callback data.
* Untrusted text is HTML-escaped (`render.py`); free text is only ever routed for the owner.

Runs with long polling inside the application's own event loop: `start()` / `stop()` drive
`Application.initialize/start` and `updater.start_polling` directly (never `run_polling`).
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any, ClassVar

from telegram import (
    BotCommand,
    BotCommandScopeChat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import Application, CallbackQueryHandler, ContextTypes, MessageHandler, filters

from .. import approvals
from ..config import Settings
from ..core import Core
from ..dashboard.onboarding import verify_telegram_code
from ..db import ACTIVE_STATES, RequestRow
from ..models import ApprovalKind
from ..models import RequestState as S
from ..sanitize import html_escape, redact, register_secret
from . import render

log = logging.getLogger(__name__)

HermesChat = Callable[[str], Awaitable[str | None]]
"""Injected owner->Hermes chat relay. Returns Hermes' reply, or None when Hermes is unavailable."""

HERMES_OFFLINE = "Hermes is offline; deterministic commands still work: /help"
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
ALLOWED_UPDATES = ["message", "callback_query"]

RETRY_STATES = frozenset({S.FAILED})
ALT_STATES = frozenset({S.AWAITING_APPROVAL, S.AWAITING_EXCEPTION, S.QUEUED, S.DOWNLOADING, S.STALLED, S.FAILED})

OWNER_COMMANDS = [
    ("pending", "Re-send pending approval cards"),
    ("active", "All active requests"),
    ("status", "Request details: /status R42"),
    ("cancel", "Propose cancelling: /cancel R42"),
    ("retry", "Propose a retry: /retry R42"),
    ("alt", "Propose an alternative release: /alt R42"),
    ("health", "Service availability"),
    ("errors", "Last 10 failed requests"),
    ("say", "Post as Jelly-bot in Discord: /say (list) or /say <n|R42|#channel> <text>"),
    ("verify", "Dashboard onboarding: /verify <code>"),
    ("help", "Owner commands"),
]


def parse_command(text: str) -> tuple[str, list[str]] | None:
    """`/status@JellyBot R42` -> ("status", ["R42"]); None if not a command."""
    t = (text or "").strip()
    if not t.startswith("/"):
        return None
    head, _, rest = t.partition(" ")
    cmd = head[1:].split("@", 1)[0].lower()
    return (cmd, rest.split()) if cmd else None


class TelegramBot:
    """Owner-facing Telegram bot.

    `bot` may be injected (tests: any object with async `send_message`, `edit_message_text`,
    `edit_message_reply_markup`); otherwise an `Application` is built from `settings.telegram_token`.
    """

    def __init__(self, core: Core, settings: Settings | None = None, *, hermes_chat: HermesChat | None = None,
                 bot: Any = None, audit_cooldown_s: float = 60.0):
        self.core = core
        self.s = settings or core.s
        self.hermes_chat = hermes_chat
        self.discord: Any = None  # DiscordBot, set by wiring; used by /say
        self.audit_cooldown_s = audit_cooldown_s
        self._audit_last: dict[int | None, float] = {}
        self.app: Application | None = None
        self.bot: Any = bot
        if bot is None:
            token = self.s.telegram_token.get_secret_value()
            register_secret(token)
            if token:
                self.app = Application.builder().token(token).build()
                self.bot = self.app.bot
                self._register_handlers(self.app)

    # --- lifecycle -----------------------------------------------------------------------
    async def start(self) -> None:
        if self.app is None:
            log.warning("telegram token not configured; owner bot disabled")
            return
        # httpx logs request URLs at INFO, and Telegram URLs contain the bot token.
        httpx_log = logging.getLogger("httpx")
        if httpx_log.getEffectiveLevel() < logging.WARNING:
            httpx_log.setLevel(logging.WARNING)
        if not (self.s.telegram_owner_user_id and self.s.telegram_owner_chat_id):
            log.warning("telegram owner user/chat id not configured: every update will be ignored")
        await self.app.initialize()
        await self.app.start()
        assert self.app.updater is not None
        await self.app.updater.start_polling(allowed_updates=ALLOWED_UPDATES, drop_pending_updates=False)
        if self.s.telegram_owner_chat_id:
            try:
                await self.app.bot.set_my_commands([BotCommand(c, d) for c, d in OWNER_COMMANDS],
                                                   scope=BotCommandScopeChat(self.s.telegram_owner_chat_id))
            except TelegramError as e:
                log.info("set_my_commands failed: %s", type(e).__name__)

    async def stop(self) -> None:
        if self.app is None:
            return
        if self.app.updater is not None and self.app.updater.running:
            await self.app.updater.stop()
        if self.app.running:
            await self.app.stop()
        await self.app.shutdown()

    def _register_handlers(self, app: Application) -> None:
        app.add_handler(CallbackQueryHandler(self._on_callback_update))
        app.add_handler(MessageHandler(filters.TEXT & filters.UpdateType.MESSAGE, self._on_message_update))
        app.add_error_handler(self._on_error)

    # --- authorization -----------------------------------------------------------------------
    def is_owner(self, user_id: int | None, chat_id: int | None) -> bool:
        return approvals.is_owner(user_id, chat_id, owner_user_id=self.s.telegram_owner_user_id,
                                  owner_chat_id=self.s.telegram_owner_chat_id)

    async def _audit_ignored(self, user_id: int | None, chat_id: int | None, what: str) -> None:
        now = time.monotonic()
        last = self._audit_last.get(user_id)
        if last is not None and now - last < self.audit_cooldown_s:
            return
        self._audit_last[user_id] = now
        if len(self._audit_last) > 1000:
            self._audit_last.clear()
        await self.core.repo.audit(f"telegram:{user_id}", "telegram.ignored_not_owner", None,
                                   {"chat": chat_id, "what": what})

    # --- OwnerNotifier -----------------------------------------------------------------------
    async def send_approval_card(self, req: RequestRow, kind: ApprovalKind, token: str, body: dict) -> int | None:
        if self.bot is None or not self.s.telegram_owner_chat_id:
            log.warning("telegram not configured; approval card for %s not sent", req.public_id)
            return None
        secret = self.core.callback_secret
        if not secret:
            raise RuntimeError("callback secret not set")
        row = [
            InlineKeyboardButton("Approve", callback_data=approvals.encode_callback(secret, "ok", token)),
            InlineKeyboardButton("Reject", callback_data=approvals.encode_callback(secret, "no", token)),
        ]
        vpn = None
        if kind is ApprovalKind.REQUEST:
            alt = await self._find_another_token(req)
            if alt:  # sibling ALTERNATIVE approval: its button approves "find another" (see pipeline)
                row.append(InlineKeyboardButton("Find another",
                                                callback_data=approvals.encode_callback(secret, "ok", alt)))
        if kind in (ApprovalKind.REQUEST, ApprovalKind.EXCEPTION):
            vpn = await self._card_vpn(req)
        msg = await self.bot.send_message(
            chat_id=self.s.telegram_owner_chat_id,
            text=render.tg_card_html(req, kind, body, dry_run=self.s.dry_run, vpn=vpn),
            parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup([row]), link_preview_options=NO_PREVIEW,
        )
        return msg.message_id

    async def _find_another_token(self, req: RequestRow) -> str | None:
        for a in await self.core.repo.pending_approvals():
            if a["request_id"] == req.id and a["kind"] == ApprovalKind.ALTERNATIVE.value \
                    and a["proposed_by"] == "system":
                return a["token"]
        return None

    async def _card_vpn(self, req: RequestRow) -> Any:
        """Fresh VPN check for the card (owner-only card: full exit IP, never the home IP). None = not configured."""
        vpn = self.core.vpn
        if vpn is None or not vpn.configured:
            return None
        try:
            return await vpn.check(label=req.public_id)
        except Exception:  # noqa: BLE001 - a card must still be sent when the check itself breaks
            log.info("VPN check for card %s failed", req.public_id)
            return None

    async def send_alert(self, text: str, *, request: RequestRow | None = None) -> None:
        if self.bot is None or not self.s.telegram_owner_chat_id:
            log.warning("telegram not configured; alert dropped")
            return
        await self._send(render.tg_alert_html(text, request))

    async def send_plain_alert(self, text: str) -> None:
        """Best-effort plain-text owner alert (no HTML rendering). Used when an outbox row is abandoned (F-09)."""
        if self.bot is None or not self.s.telegram_owner_chat_id:
            log.warning("telegram not configured; plain alert dropped")
            return
        await self.bot.send_message(chat_id=self.s.telegram_owner_chat_id, text=text[:3500],
                                    link_preview_options=NO_PREVIEW)

    async def _send(self, html: str) -> None:
        await self.bot.send_message(chat_id=self.s.telegram_owner_chat_id, text=html, parse_mode=ParseMode.HTML,
                                    link_preview_options=NO_PREVIEW)

    # --- handler logic (no telegram objects) -------------------------------------------------
    async def handle_text(self, text: str, user_id: int | None, chat_id: int | None) -> str | None:
        """Returns the HTML reply, or None for no reply (non-owner)."""
        if not self.is_owner(user_id, chat_id):
            await self._audit_ignored(user_id, chat_id, "message")
            return None
        parsed = parse_command(text)
        if parsed is None:
            return await self._hermes(text)
        cmd, args = parsed
        if cmd == "say":  # needs the raw text (keeps line breaks)
            return await self._cmd_say(text)
        handler = self._COMMANDS.get(cmd)
        if handler is None:
            return "Unknown command. /help"
        return await handler(self, args)

    async def handle_callback(self, data: str, user_id: int | None, chat_id: int | None) -> str:
        """`core.decide` does the owner check, MAC check and single-use compare-and-set."""
        return await self.core.decide(callback_data=data or "", user_id=user_id, chat_id=chat_id)

    async def _hermes(self, text: str) -> str:
        if self.hermes_chat is None or not self.core.s.hermes_enabled:
            return HERMES_OFFLINE
        try:
            reply = await self.hermes_chat(text)
        except Exception as e:  # noqa: BLE001 - Hermes is optional; any failure = offline
            log.warning("hermes chat failed: %s", type(e).__name__)
            reply = None
        if not reply:
            return HERMES_OFFLINE
        return html_escape(redact(reply, keep_paths=True, limit=render.TG_MAX - 100))

    async def _req_arg(self, args: list[str], usage: str) -> tuple[RequestRow | None, str | None]:
        pid = render.normalize_public_id(args[0]) if args else None
        if pid is None:
            return None, usage
        req = await self.core.get_request(pid)
        return (req, None) if req else (None, f"Unknown request {html_escape(pid)}.")

    async def _cmd_help(self, args: list[str]) -> str:
        return render.tg_help_html() + (
            "\n/verify &lt;code&gt; — dashboard onboarding: confirm the Telegram code shown in the dashboard")

    async def _cmd_pending(self, args: list[str]) -> str:
        pending = await self.core.repo.pending_approvals()
        sent = 0
        for appr in pending:
            if appr["kind"] == ApprovalKind.ALTERNATIVE.value and appr["proposed_by"] == "system":
                continue  # shown on its REQUEST card ("Find another"), never as a card of its own
            req = await self.core.repo.get(appr["request_id"])
            if req is None:
                continue
            kind = ApprovalKind(appr["kind"])
            try:
                msg_id = await self.send_approval_card(req, kind, appr["token"], json.loads(appr["payload"]))
            except Exception as e:  # noqa: BLE001 - one bad card must not stop the others
                log.warning("re-sending card %s failed: %s", appr["token"], type(e).__name__)
                continue
            if msg_id and kind is ApprovalKind.REQUEST:
                await self.core.repo.update_fields(req.id, telegram_message_id=msg_id)
            sent += 1
        if not pending:
            return "No pending approvals."
        return (f"{sent} of {len(pending)} pending approval card(s) re-sent above. "
                "This includes any cards whose earlier delivery failed: undeliverable cards are re-sent "
                "from the approvals table.")

    async def _cmd_status(self, args: list[str]) -> str:
        req, err = await self._req_arg(args, "Usage: /status R42")
        return err if req is None else render.tg_status_html(req)

    async def _cmd_active(self, args: list[str]) -> str:
        reqs = await self.core.repo.list_by_state(ACTIVE_STATES)
        return render.tg_list_html("Active requests", reqs[-60:], empty="No active requests.")

    async def _cmd_cancel(self, args: list[str]) -> str:
        pid = render.normalize_public_id(args[0]) if args else None
        if pid is None:
            return "Usage: /cancel R42"
        return html_escape(await self.core.owner_request_cancel(pid))

    async def _propose(self, args: list[str], kind: ApprovalKind, allowed: frozenset[S], verb: str) -> str:
        req, err = await self._req_arg(args, f"Usage: /{'retry' if kind is ApprovalKind.RETRY else 'alt'} R42")
        if req is None:
            return err or ""
        if req.state_enum not in allowed:
            return f"{html_escape(req.public_id)} cannot {verb} in state {html_escape(req.state)}."
        await self.core.propose(req, kind, {"action": kind.value, "state": req.state}, proposed_by="owner")
        return f"Confirm {kind.value} for {html_escape(req.public_id)} with the buttons above."

    async def _cmd_retry(self, args: list[str]) -> str:
        return await self._propose(args, ApprovalKind.RETRY, RETRY_STATES, "be retried")

    async def _cmd_alt(self, args: list[str]) -> str:
        return await self._propose(args, ApprovalKind.ALTERNATIVE, ALT_STATES, "get an alternative")

    async def _cmd_health(self, args: list[str]) -> str:
        av = self.core.availability
        try:
            summary = av.summary()
        except Exception as e:  # noqa: BLE001 - health summary is best-effort
            summary = {"error": type(e).__name__}
        return render.tg_health_html(av.state.value, summary)

    async def _cmd_errors(self, args: list[str]) -> str:
        failed = await self.core.repo.list_by_state((S.FAILED.value,))
        return render.tg_errors_html(list(reversed(failed[-10:])))

    async def _cmd_say(self, text: str) -> str:
        """`/say` lists the Discord channels; `/say <n|R42|#channel|channel id> <message>` posts as the bot."""
        if self.discord is None:
            return "Discord is not enabled."
        parts = re.split(r"\s+", text.strip(), maxsplit=2)  # "/say", target, message (line breaks kept)
        target = parts[1] if len(parts) > 1 else ""
        body = parts[2] if len(parts) > 2 else ""
        if not target:
            targets = self.discord.say_targets()
            if not targets:
                return "No Discord channels available (is the bot connected?)."
            lines = [f"{i}. {html_escape(label)}" for i, (label, _) in enumerate(targets, 1)]
            return ("<b>Discord channels</b>\n" + "\n".join(lines[:80]) +
                    "\n\n/say &lt;number&gt; &lt;message&gt; — post there\n"
                    "/say R42 &lt;message&gt; — reply under that request's status message\n"
                    "/say #channel &lt;message&gt; — by name (when unique)\nNobody is pinged.")
        if not body.strip():
            return "Usage: /say &lt;number|R42|#channel&gt; &lt;message&gt;"
        return html_escape(await self.discord.say(target, body))

    async def _cmd_verify(self, args: list[str]) -> str:
        if not args:
            return "Usage: /verify 123456 (the code the dashboard sent you)"
        return html_escape(await verify_telegram_code(self.core.repo, args[0]))

    _COMMANDS: ClassVar[dict[str, Callable[[TelegramBot, list[str]], Awaitable[str]]]] = {
        "help": _cmd_help, "start": _cmd_help, "pending": _cmd_pending, "status": _cmd_status,
        "active": _cmd_active, "cancel": _cmd_cancel, "retry": _cmd_retry, "alt": _cmd_alt,
        "health": _cmd_health, "errors": _cmd_errors, "verify": _cmd_verify,
    }

    # --- telegram glue -------------------------------------------------------------------------
    async def _on_message_update(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
        if msg is None or not msg.text or chat is None:
            return
        reply = await self.handle_text(msg.text, user.id if user else None, chat.id)
        if reply:
            await self.bot.send_message(chat_id=chat.id, text=reply, parse_mode=ParseMode.HTML,
                                        link_preview_options=NO_PREVIEW)

    async def _on_callback_update(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        if q is None:
            return
        user_id = q.from_user.id if q.from_user else None
        message = q.message
        chat_id = message.chat.id if message is not None else None
        owner = self.is_owner(user_id, chat_id)
        result = await self.handle_callback(q.data or "", user_id, chat_id)  # also audits non-owners
        if not owner:
            await self._answer(q)  # stop the spinner, say nothing
            return
        await self._answer(q, result[:190])
        if message is None or not render.card_closes_on(result):
            return
        base = getattr(message, "text_html", None)
        try:
            if base:
                await self.bot.edit_message_text(
                    chat_id=chat_id, message_id=message.message_id, text=render.tg_card_outcome_html(base, result),
                    parse_mode=ParseMode.HTML, reply_markup=None, link_preview_options=NO_PREVIEW,
                )
            else:  # inaccessible/old message: at least drop the buttons
                await self.bot.edit_message_reply_markup(chat_id=chat_id, message_id=message.message_id,
                                                         reply_markup=None)
        except TelegramError as e:
            log.info("could not edit approval card: %s", type(e).__name__)

    @staticmethod
    async def _answer(q: Any, text: str | None = None) -> None:
        """Stop the button spinner. Telegram rejects answers to stale (>15s) queries; that is harmless."""
        try:
            await q.answer(text=text)
        except TelegramError as e:
            log.info("callback answer failed: %s", type(e).__name__)

    async def _on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        err = context.error
        log.error("telegram handler error: %s: %s", type(err).__name__, redact(str(err), limit=200))


__all__ = ["HERMES_OFFLINE", "HermesChat", "TelegramBot", "parse_command"]
