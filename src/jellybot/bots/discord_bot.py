"""Discord front-end: slash commands for users + the `UserNotifier` port.

Design:
* Commands are guild-scoped (synced only to `settings.discord_guild_ids`); an empty
  allowlist refuses everything. Intents are minimal (`guilds`; message intents only
  when the optional `!jellyadd` alias is enabled).
* Command logic lives in plain methods taking a `Caller` (no discord objects), so it
  is unit-testable; the slash-command callbacks are thin glue.
* Status messages are edited in place, throttled to `discord_edit_min_interval_s`
  except on state changes. Rendering is in `render.py` and reads public fields only.

This module deliberately does not use `from __future__ import annotations`:
discord.py inspects slash-command callback annotations at runtime.
"""

import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import discord
from discord import app_commands

from ..config import Settings
from ..core import Core, SubmitResult
from ..db import RequestRow
from ..models import MediaType, RequestSource
from ..sanitize import clean_user_text, discord_escape, redact
from . import render

log = logging.getLogger(__name__)

TitleSearch = Callable[[str], Awaitable[Sequence[tuple[str, str]]]]
"""Injected autocomplete backend: query -> [(label, value)]. Wired by the lead (Radarr/Sonarr lookup)."""

MAX_TRACKED_REPORTERS = 1000  # bound for the per-user report cooldown table (F-18)
REFUSAL = "You are not allowed to use Jellykeeperr here."
NOT_YOURS = "I couldn't find that request among your requests."
NO_MENTIONS = discord.AllowedMentions.none()
BANG_USAGE = "Usage: `!jellyadd <title> <year> [movie|tv] [season]` — e.g. `!jellyadd The Lucy Show 1962 tv 3`"


# --- pure pieces -------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class Caller:
    """Who invoked a command, where. `event_id` is the interaction (or message) snowflake."""

    user_id: int
    user_name: str
    guild_id: int | None
    channel_id: int | None
    parent_channel_id: int | None = None  # thread parent, if any
    role_ids: frozenset[int] = frozenset()
    event_id: int = 0


def is_authorized(settings: Settings, caller: Caller) -> bool:
    """Guild allowlist is mandatory (empty = deny all); channel/user/role lists apply when set (AND)."""
    if not settings.discord_guild_ids or caller.guild_id not in settings.discord_guild_ids:
        return False
    if settings.discord_channel_ids:
        where = {c for c in (caller.channel_id, caller.parent_channel_id) if c is not None}
        if not where & set(settings.discord_channel_ids):
            return False
    if settings.discord_user_ids and caller.user_id not in settings.discord_user_ids:
        return False
    return not (settings.discord_role_ids and not caller.role_ids & set(settings.discord_role_ids))


def idempotency_key(caller: Caller) -> str:
    return f"discord:{caller.event_id}"


_BANG = re.compile(
    r"^!jellyadd\s+(?P<title>.+?)\s+(?P<year>\d{4})"
    r"(?:\s+(?P<type>movie|tv))?(?:\s+(?:s|season\s*)?(?P<season>\d{1,3}))?\s*$",
    re.IGNORECASE | re.DOTALL,
)


def parse_bang(text: str) -> dict[str, Any] | None:
    """`!jellyadd <title> <year> [movie|tv] [season]` -> submit kwargs, or None."""
    m = _BANG.match((text or "").strip())
    if not m:
        return None
    season = int(m["season"]) if m["season"] is not None else None
    kind = (m["type"] or ("tv" if season is not None else "movie")).lower()
    return {"title": m["title"], "year": int(m["year"]), "media_type": MediaType(kind), "season": season}


@dataclass(slots=True)
class _Rendered:
    state: str
    fingerprint: str
    at: float


@dataclass(slots=True)
class _StatusLock:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


class EditThrottle:
    """Decides whether a status message edit is due.

    Always edit on a state change (or when nothing is known, e.g. after restart);
    never edit when the rendered content is identical; otherwise at most once per
    `min_interval_s` (using the later of the in-memory and persisted edit times).
    """

    # Progress-bar cadence while DOWNLOADING (owner's schedule): every 30 s for the first 5 minutes,
    # every minute for the next 10 minutes, then every 5 minutes. State changes are always shown immediately.
    DOWNLOAD_SCHEDULE: tuple[tuple[float, float], ...] = ((5 * 60, 30.0), (15 * 60, 60.0), (float("inf"), 300.0))

    def __init__(self, min_interval_s: float, max_entries: int = 2000):
        self.min_interval_s = min_interval_s
        self.max_entries = max_entries
        self._mem: dict[int, _Rendered] = {}
        self._download_started: dict[int, float] = {}

    def interval_for(self, request_id: int, state: str, now: float) -> float:
        if state != "downloading":
            self._download_started.pop(request_id, None)
            return self.min_interval_s
        started = self._download_started.setdefault(request_id, now)
        age = now - started
        for upto, every in self.DOWNLOAD_SCHEDULE:
            if age < upto:
                return max(self.min_interval_s, every)
        return self.DOWNLOAD_SCHEDULE[-1][1]

    def should_edit(self, request_id: int, state: str, fingerprint: str, db_last_edit_at: float | None,
                    now: float) -> bool:
        interval = self.interval_for(request_id, state, now)
        last = self._mem.get(request_id)
        if last is None or last.state != state:
            return True
        if last.fingerprint == fingerprint:
            return False
        last_at = max(last.at, db_last_edit_at or 0.0)
        # 2 s slack: the monitor polls every 30 s, so a strict ">= 30" would skip every other poll.
        return now - last_at >= interval - 2.0

    def record(self, request_id: int, state: str, fingerprint: str, now: float) -> None:
        self._mem.pop(request_id, None)
        self._mem[request_id] = _Rendered(state, fingerprint, now)
        while len(self._mem) > self.max_entries:
            old = next(iter(self._mem))
            self._mem.pop(old)
            self._download_started.pop(old, None)

    def forget(self, request_id: int) -> None:
        self._mem.pop(request_id, None)
        self._download_started.pop(request_id, None)


def build_embed(req: RequestRow) -> discord.Embed:
    data = render.discord_status_embed(req)
    e = discord.Embed(title=data["title"], description=data["description"], colour=data["colour"])
    for name, value, inline in data["fields"]:
        e.add_field(name=name, value=value, inline=inline)
    e.set_footer(text=data["footer"])
    return e


def caller_from_interaction(interaction: discord.Interaction) -> Caller:
    user = interaction.user
    return Caller(
        user_id=user.id,
        user_name=getattr(user, "display_name", None) or user.name,
        guild_id=interaction.guild_id,
        channel_id=interaction.channel_id,
        parent_channel_id=getattr(interaction.channel, "parent_id", None),
        role_ids=frozenset(r.id for r in getattr(user, "roles", ()) or ()),
        event_id=interaction.id,
    )


def caller_from_message(message: discord.Message) -> Caller:
    author = message.author
    return Caller(
        user_id=author.id,
        user_name=getattr(author, "display_name", None) or author.name,
        guild_id=message.guild.id if message.guild else None,
        channel_id=message.channel.id,
        parent_channel_id=getattr(message.channel, "parent_id", None),
        role_ids=frozenset(r.id for r in getattr(author, "roles", ()) or ()),
        event_id=message.id,
    )


# --- the bot ------------------------------------------------------------------------------

class _JellyClient(discord.Client):
    def __init__(self, bot: "DiscordBot", intents: discord.Intents):
        super().__init__(
            intents=intents,
            allowed_mentions=NO_MENTIONS,
            max_messages=None,  # no message cache (memory cap)
            member_cache_flags=discord.MemberCacheFlags.none(),
            chunk_guilds_at_startup=False,
        )
        self.bot = bot
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self) -> None:
        await self.bot._sync_commands()

    async def on_ready(self) -> None:
        log.info("discord connected as %s (guilds: %s)", self.user, [g.id for g in self.guilds])

    async def on_message(self, message: discord.Message) -> None:
        await self.bot._on_message(message)


class DiscordBot:
    """Discord bot + `core.UserNotifier` implementation.

    `title_search`: optional async callable `query -> [(label, value)]` for /jellyadd autocomplete.
    """

    def __init__(self, core: Core, settings: Settings | None = None, *, title_search: TitleSearch | None = None,
                 autocomplete_timeout_s: float = 2.0, autocomplete_debounce_s: float = 0.25,
                 report_cooldown_s: float = 30.0):
        self.core = core
        self.s = settings or core.s
        self.title_search = title_search
        self.autocomplete_timeout_s = autocomplete_timeout_s
        self.autocomplete_debounce_s = autocomplete_debounce_s
        self.report_cooldown_s = report_cooldown_s
        self.throttle = EditThrottle(self.s.discord_edit_min_interval_s)
        self._locks: dict[int, _StatusLock] = {}  # per-request; entries exist only while in use (F-18)
        self._ac_cache: dict[str, tuple[float, list[tuple[str, str]]]] = {}
        self._ac_seq: dict[int, int] = {}
        self._last_report: dict[int, float] = {}
        self._task: asyncio.Task | None = None
        self.client = _JellyClient(self, self.intents(self.s))
        self._register_commands(self.client.tree)

    @staticmethod
    def intents(settings: Settings) -> discord.Intents:
        intents = discord.Intents.none()
        intents.guilds = True  # channel/role cache for interactions
        if settings.discord_bang_alias:
            intents.guild_messages = True
            intents.message_content = True  # privileged; only requested when the alias is on
        return intents

    # --- lifecycle -----------------------------------------------------------------------
    async def start(self) -> None:
        """Connects in a background task (returns immediately)."""
        token = self.s.discord_token.get_secret_value()
        if not token:
            log.warning("discord token not configured; Discord bot disabled")
            return
        if not self.s.discord_guild_ids:
            log.warning("JELLYBOT_DISCORD_GUILD_IDS is empty: every command will be refused")
        self._task = asyncio.create_task(self.client.start(token), name="discord-bot")
        self._task.add_done_callback(self._task_done)

    async def stop(self) -> None:
        if not self.client.is_closed():
            await self.client.close()
        if self._task is not None:
            done, _ = await asyncio.wait({self._task}, timeout=10)
            if not done:
                self._task.cancel()
            self._task = None

    @staticmethod
    def _task_done(task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            log.error("discord bot stopped: %s", type(task.exception()).__name__)

    async def _sync_commands(self) -> None:
        tree = self.client.tree
        for gid in self.s.discord_guild_ids:
            guild = discord.Object(id=gid)
            tree.copy_global_to(guild=guild)
            try:
                synced = await tree.sync(guild=guild)
                log.info("synced %d slash commands to guild %s", len(synced), gid)
            except discord.HTTPException as e:
                log.error("command sync failed for guild %s: %s", gid, e.status)
            except Exception:  # one guild must never block the others
                log.exception("command sync failed for guild %s", gid)

    # --- command logic (no discord objects) ----------------------------------------------
    async def submit(self, caller: Caller, *, title: str, year: int | None, media_type: MediaType,
                     season: int | str | None, episode: int | str | None = None) -> SubmitResult:
        if not is_authorized(self.s, caller):
            return SubmitResult(False, REFUSAL)
        return await self.core.submit_request(
            source=RequestSource.DISCORD, idempotency_key=idempotency_key(caller),
            requester_id=str(caller.user_id), requester_name=caller.user_name,
            media_type=media_type, title=title, year=year, season=season, episode=episode,
        )

    async def publish_status(self, req: RequestRow, send: Callable[[discord.Embed], Awaitable[Any]]) -> bool:
        """Post the single public status message for a new request and remember where it is."""
        if req.discord_message_id:  # idempotent replay: already posted
            return False
        # The pipeline may already have moved on (e.g. "already in Jellyfin" resolves within a second), and its
        # status edit was skipped because this message did not exist yet: post the current state, not the
        # submit-time snapshot, then catch up on anything that changed while the message was being sent.
        posted = await self.core.repo.get(req.id) or req
        msg = await send(build_embed(posted))
        now = time.time()
        await self.core.repo.update_fields(req.id, discord_channel_id=str(msg.channel.id),
                                           discord_message_id=str(msg.id), discord_last_edit_at=now)
        self.throttle.record(req.id, posted.state, render.embed_fingerprint(render.discord_status_embed(posted)),
                             now)
        fresh = await self.core.repo.get(req.id)
        if fresh is not None and render.embed_fingerprint(render.discord_status_embed(fresh)) != \
                render.embed_fingerprint(render.discord_status_embed(posted)):
            await self.update_status(fresh)
        return True

    async def _note_interaction(self, caller: Caller) -> None:
        """Dashboard onboarding marker: an authorized interaction was handled now. Best effort, never raises."""
        if not is_authorized(self.s, caller):
            return
        try:
            await self.core.repo.kv_set("discord:last_interaction", str(time.time()))
        except Exception:
            log.debug("could not record the discord interaction marker", exc_info=True)

    def status_text(self, caller: Caller) -> str:
        if not is_authorized(self.s, caller):
            return REFUSAL
        return f"Jellykeeperr is **{'online' if self.core.accepting_requests else 'offline'}**."

    async def requests_text(self, caller: Caller) -> str:
        if not is_authorized(self.s, caller):
            return REFUSAL
        reqs = await self.core.user_requests(RequestSource.DISCORD, str(caller.user_id))
        if not reqs:
            return "You have no active requests."
        out = ["**Your active requests**"]
        used = len(out[0])
        for r in reqs[:20]:
            line = render.public_status_line(r)
            if used + len(line) + 1 > 1900:  # whole lines only, never a cut through markdown
                break
            out.append(line)
            used += len(line) + 1
        return "\n".join(out)

    def help_text(self, caller: Caller) -> str:
        return render.discord_help_text() if is_authorized(self.s, caller) else REFUSAL

    async def report(self, caller: Caller, request_id: str, problem: str) -> str:
        if not is_authorized(self.s, caller):
            return REFUSAL
        pid = render.normalize_public_id(request_id)
        req = await self.core.get_request(pid) if pid else None
        if req is None or req.source != RequestSource.DISCORD.value or req.requester_id != str(caller.user_id):
            return NOT_YOURS
        problem_clean = redact(clean_user_text(problem or "", limit=500), limit=500)
        if not problem_clean:
            return "Please describe the problem."
        now = time.monotonic()
        last = self._last_report.get(caller.user_id)
        if last is not None and now - last < self.report_cooldown_s:
            return "You just sent a report. Please wait a moment before sending another."
        self._last_report.pop(caller.user_id, None)
        self._last_report[caller.user_id] = now  # re-inserted: dict order is oldest-first
        self._bound_reports(now)
        await self.core.repo.audit(f"discord:{caller.user_id}", "request.report", req.id, {"problem": problem_clean})
        text = (f"Problem report from {clean_user_text(caller.user_name, limit=64)} (Discord) "
                f"for {req.public_id}: {problem_clean}")
        try:
            if self.core.owner is None:
                raise RuntimeError("no owner notifier")
            await self.core.owner.send_alert(text, request=req)
        except Exception:  # noqa: BLE001 - any delivery failure falls back to the outbox
            log.warning("report alert for %s not delivered now; queued", req.public_id)
            await self.core.repo.enqueue_notification("telegram_alert", f"report:{caller.event_id}",
                                                      {"text": text, "request_id": req.id}, req.id)
            self.core.wake.notify.set()
        return f"Thanks — your report for {req.public_id} was forwarded to the owner."

    async def autocomplete(self, caller: Caller, current: str) -> list[tuple[str, str]]:
        if not is_authorized(self.s, caller):
            return []
        q = clean_user_text(current or "", limit=100)
        results: list[tuple[str, str]] = []
        if self.title_search is not None and len(q) >= 2:
            key = q.lower()
            now = time.monotonic()
            hit = self._ac_cache.get(key)
            if hit and now - hit[0] < 300:
                results = hit[1]
            else:
                seq = self._ac_seq.get(caller.user_id, 0) + 1
                self._ac_seq[caller.user_id] = seq
                if self.autocomplete_debounce_s:
                    await asyncio.sleep(self.autocomplete_debounce_s)
                if self._ac_seq.get(caller.user_id) == seq:  # no newer keystroke from this user
                    try:
                        found = await asyncio.wait_for(self.title_search(q), self.autocomplete_timeout_s)
                        results = [(str(a), str(b)) for a, b in list(found or [])[:25]]
                    except Exception as e:  # noqa: BLE001 - timeout / backend down: just echo the typed text
                        log.debug("title search failed: %s", type(e).__name__)
                    else:
                        self._ac_cache[key] = (now, results)
                        while len(self._ac_cache) > 256:
                            self._ac_cache.pop(next(iter(self._ac_cache)))
        return render.autocomplete_choices(q, results)

    def _bound_reports(self, now: float) -> None:
        """Keep `_last_report` at most MAX_TRACKED_REPORTERS: expired cooldowns first, then oldest."""
        if len(self._last_report) <= MAX_TRACKED_REPORTERS:
            return
        for uid, at in list(self._last_report.items()):
            if now - at >= self.report_cooldown_s:
                del self._last_report[uid]
        while len(self._last_report) > MAX_TRACKED_REPORTERS:
            self._last_report.pop(next(iter(self._last_report)))

    @asynccontextmanager
    async def _status_lock(self, request_id: int) -> AsyncIterator[None]:
        """Serializes status edits per request. The lock entry is removed on every exit path once unused."""
        entry = self._locks.get(request_id)
        if entry is None:
            entry = self._locks[request_id] = _StatusLock()
        entry.users += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.users -= 1
            if entry.users == 0 and self._locks.get(request_id) is entry:
                del self._locks[request_id]

    # --- UserNotifier --------------------------------------------------------------------
    async def update_status(self, req: RequestRow) -> None:
        if not req.discord_message_id or not req.discord_channel_id:
            return
        async with self._status_lock(req.id):
            data = render.discord_status_embed(req)
            fp = render.embed_fingerprint(data)
            now = time.time()
            if not self.throttle.should_edit(req.id, req.state, fp, req.discord_last_edit_at, now):
                return
            try:
                await self._edit_message(int(req.discord_channel_id), int(req.discord_message_id), build_embed(req))
            except discord.NotFound:
                log.info("status message for %s was deleted; no further edits", req.public_id)
                await self.core.repo.update_fields(req.id, discord_message_id=None)
                self.throttle.forget(req.id)
                return
            except discord.Forbidden:
                log.warning("no permission to edit the status message for %s", req.public_id)
                self.throttle.record(req.id, req.state, fp, now)  # don't hammer
                return
            self.throttle.record(req.id, req.state, fp, now)
            await self.core.repo.update_fields(req.id, discord_last_edit_at=now)

    async def notify_requester(self, req: RequestRow, text: str) -> None:
        """Tell the requester their title is ready: @mention in the request's channel (replying to the request's
        status message) and/or a DM, per settings. Only that one user is pingable; nothing else is."""
        if req.source != RequestSource.DISCORD.value:
            return
        body = discord_escape(redact(text, limit=1800))
        try:
            user_id = int(req.requester_id)
        except (TypeError, ValueError):
            return
        if self.s.discord_ping_on_available and req.discord_channel_id:
            try:
                await self._send_ping(int(req.discord_channel_id), req.discord_message_id, user_id, body)
            except (discord.HTTPException, ValueError) as e:
                log.warning("ping for %s failed: %s", req.public_id, type(e).__name__)
        if self.s.discord_dm_on_available:
            try:
                await self._send_dm(user_id, body)
            except discord.Forbidden:
                log.info("requester of %s does not accept DMs", req.public_id)
            except (discord.HTTPException, ValueError) as e:
                log.warning("DM for %s failed: %s", req.public_id, type(e).__name__)

    # --- owner "/say" (relayed from the owner-only Telegram bot) ---------------------------------
    def say_targets(self) -> list[tuple[str, int]]:
        """Text channels in the configured guilds the bot can post in, as (label, channel_id), stable order."""
        out: list[tuple[str, int]] = []
        for gid in self.s.discord_guild_ids:
            guild = self.client.get_guild(gid)
            if guild is None:
                continue
            me = guild.me
            for ch in sorted(guild.text_channels, key=lambda c: (c.position, c.id)):
                if me is not None and not ch.permissions_for(me).send_messages:
                    continue
                out.append((f"{guild.name} › #{ch.name}", ch.id))
        return out

    async def say(self, target: str, text: str) -> str:
        """Post the owner's text as the bot. `target`: a number from `say_targets`, a request id (replies to its
        status message), a #channel name (must be unique) or a channel id in a configured guild.
        Nobody is ever pinged (no @everyone/roles/users). Returns a plain-text result for the owner."""
        text = (text or "").strip()
        if not text:
            return "Nothing to send."
        if len(text) > 2000:
            return f"Too long for Discord ({len(text)}/2000 characters)."
        if not self.client.is_ready():
            return "Discord is not connected right now."
        targets = self.say_targets()
        t = target.strip()
        channel_id: int | None = None
        reply_to: int | None = None
        label = t
        pid = render.normalize_public_id(t) if t[:1] in ("r", "R") else None  # bare numbers = channel list
        if pid is not None:
            req = await self.core.get_request(pid)
            if req is None:
                return f"Unknown request {pid}."
            if not req.discord_channel_id:
                return f"{pid} has no Discord status message to reply to."
            channel_id = int(req.discord_channel_id)
            reply_to = int(req.discord_message_id) if req.discord_message_id else None
            label = f"{pid} ({req.title})"
        elif t.isdigit() and 1 <= int(t) <= len(targets):
            label, channel_id = targets[int(t) - 1]
        elif t.isdigit():
            ids = {cid: lbl for lbl, cid in targets}
            if int(t) not in ids:
                return "Unknown channel: use /say to list the channels."
            channel_id, label = int(t), ids[int(t)]
        else:
            name = t.lstrip("#").lower()
            hits = [(lbl, cid) for lbl, cid in targets if lbl.rsplit("#", 1)[-1].lower() == name]
            if not hits:
                return f"No channel named #{name}: use /say to list the channels."
            if len(hits) > 1:
                return f"#{name} exists in several servers: use its number from /say."
            label, channel_id = hits[0]
        try:
            await self._send_text(channel_id, text, reply_to)
        except discord.Forbidden:
            return f"Not allowed to post in {label}."
        except (discord.HTTPException, ValueError) as e:
            log.warning("owner /say to %s failed: %s", channel_id, type(e).__name__)
            return f"Sending to {label} failed ({type(e).__name__})."
        await self.core.repo.audit("owner", "discord.say", None, {"channel": channel_id, "chars": len(text)})
        return f"Sent to {label}."

    # --- discord I/O (overridden in tests) ---------------------------------------------------
    async def _edit_message(self, channel_id: int, message_id: int, embed: discord.Embed) -> None:
        msg = self.client.get_partial_messageable(channel_id).get_partial_message(message_id)
        await msg.edit(embed=embed, allowed_mentions=NO_MENTIONS)

    async def _send_ping(self, channel_id: int, message_id: object, user_id: int, text: str) -> None:
        channel = self.client.get_partial_messageable(channel_id)
        reference = None
        if message_id:
            reference = channel.get_partial_message(int(message_id)).to_reference(fail_if_not_exists=False)
        await channel.send(content=f"<@{user_id}> {text}", reference=reference,
                           allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, replied_user=False,
                                                                    users=[discord.Object(id=user_id)]))

    async def _send_text(self, channel_id: int, text: str, reply_to: int | None = None) -> None:
        channel = self.client.get_partial_messageable(channel_id)
        reference = None
        if reply_to:
            reference = channel.get_partial_message(reply_to).to_reference(fail_if_not_exists=False)
        await channel.send(content=text, reference=reference, allowed_mentions=NO_MENTIONS)

    async def _send_dm(self, user_id: int, text: str) -> None:
        user = self.client.get_user(user_id) or await self.client.fetch_user(user_id)
        await user.send(text, allowed_mentions=NO_MENTIONS)

    # --- discord glue ---------------------------------------------------------------------------
    async def _on_message(self, message: discord.Message) -> None:
        if not self.s.discord_bang_alias or message.author.bot or message.guild is None:
            return
        if not (message.content or "").lower().startswith("!jellyadd"):
            return
        caller = caller_from_message(message)
        if not is_authorized(self.s, caller):
            return  # no ephemeral replies for text messages: ignore silently
        parsed = parse_bang(message.content)
        if parsed is None:
            await message.reply(BANG_USAGE, allowed_mentions=NO_MENTIONS, mention_author=False)
            return
        res = await self.submit(caller, **parsed)
        if res.ok and res.request is not None:
            try:
                await self.publish_status(res.request, lambda e: message.reply(
                    embed=e, allowed_mentions=NO_MENTIONS, mention_author=False))
                return
            except discord.HTTPException as e:
                log.warning("could not post status for %s: %s", res.request.public_id, e.status)
        await message.reply(res.message, allowed_mentions=NO_MENTIONS, mention_author=False)

    def _register_commands(self, tree: app_commands.CommandTree) -> None:
        bot = self

        @tree.command(name="jellyadd", description="Request a movie, a TV season or one TV episode")
        @app_commands.describe(title="Title to request", media_type="movie or tv",
                               year="Release year (shows: year it first aired)",
                               season="TV season: s01, S1, season 1 or 1 (required for TV)",
                               episode="Optional single episode: 5, e05 or E5 (needs a season)")
        @app_commands.rename(media_type="type")
        @app_commands.choices(media_type=[app_commands.Choice(name="movie", value="movie"),
                                          app_commands.Choice(name="tv", value="tv")])
        async def jellyadd(interaction: discord.Interaction, title: app_commands.Range[str, 1, 200],
                           year: app_commands.Range[int, 1888, 2100],
                           media_type: app_commands.Choice[str],
                           season: app_commands.Range[str, 1, 20] | None = None,
                           episode: app_commands.Range[str, 1, 10] | None = None) -> None:
            caller = caller_from_interaction(interaction)
            if not is_authorized(bot.s, caller):
                await interaction.response.send_message(REFUSAL, ephemeral=True)
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            res = await bot.submit(caller, title=title, year=year, media_type=MediaType(media_type.value),
                                   season=season, episode=episode)
            text = res.message
            if res.ok and res.request is not None:
                channel = interaction.channel
                if channel is None or not hasattr(channel, "send"):
                    channel = bot.client.get_partial_messageable(interaction.channel_id or 0)
                try:
                    await bot.publish_status(res.request, lambda e: channel.send(embed=e,
                                                                                allowed_mentions=NO_MENTIONS))
                except discord.HTTPException as e:
                    log.warning("could not post status for %s: %s", res.request.public_id, e.status)
                    text += " (I couldn't post a status message in this channel; use /jellyrequests.)"
            await interaction.followup.send(text, ephemeral=True, allowed_mentions=NO_MENTIONS)
            await bot._note_interaction(caller)

        @jellyadd.autocomplete("title")
        async def _title_ac(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
            pairs = await bot.autocomplete(caller_from_interaction(interaction), current)
            return [app_commands.Choice(name=label, value=value) for label, value in pairs]

        @tree.command(name="jellystatus", description="Is Jellykeeperr online?")
        async def jellystatus(interaction: discord.Interaction) -> None:
            caller = caller_from_interaction(interaction)
            await interaction.response.send_message(bot.status_text(caller), ephemeral=True)
            await bot._note_interaction(caller)

        @tree.command(name="jellyrequests", description="Your active requests")
        async def jellyrequests(interaction: discord.Interaction) -> None:
            caller = caller_from_interaction(interaction)
            if not is_authorized(bot.s, caller):
                await interaction.response.send_message(REFUSAL, ephemeral=True)
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            await interaction.followup.send(await bot.requests_text(caller), ephemeral=True,
                                            allowed_mentions=NO_MENTIONS)
            await bot._note_interaction(caller)

        @tree.command(name="help", description="How to use Jellykeeperr")
        async def help_cmd(interaction: discord.Interaction) -> None:
            caller = caller_from_interaction(interaction)
            await interaction.response.send_message(bot.help_text(caller), ephemeral=True)
            await bot._note_interaction(caller)

        @tree.command(name="jellyreport", description="Report a problem with one of your requests")
        @app_commands.describe(request_id="Your request id, e.g. R42", problem="What is wrong?")
        async def jellyreport(interaction: discord.Interaction, request_id: app_commands.Range[str, 1, 16],
                              problem: app_commands.Range[str, 1, 500]) -> None:
            caller = caller_from_interaction(interaction)
            if not is_authorized(bot.s, caller):
                await interaction.response.send_message(REFUSAL, ephemeral=True)
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            await interaction.followup.send(await bot.report(caller, request_id, problem), ephemeral=True,
                                            allowed_mentions=NO_MENTIONS)
            await bot._note_interaction(caller)

        @tree.error
        async def _on_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
            log.error("discord command failed: %s", type(getattr(error, "original", error)).__name__,
                      exc_info=getattr(error, "original", error))
            msg = "Something went wrong. Please try again later."
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(msg, ephemeral=True)
                else:
                    await interaction.response.send_message(msg, ephemeral=True)
            except discord.HTTPException:
                pass
