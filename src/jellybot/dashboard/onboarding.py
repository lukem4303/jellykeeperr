"""Owner onboarding: ordered, re-runnable checks that prove a Jellykeeperr install works end to end.

Step ids and their order are part of docs/DASHBOARD.md. A step unlocks once every earlier step is passed or
skipped. Results persist as JSON in kv `onboarding:<id>`; `view()` only reads them, `run_test()` refreshes one.

Conventions:
* A check that raises becomes a failed Check (exception type and redacted message), never an error response.
* Warn-only checks are ok=True with a detail starting with "warning:".
* Writes are limited to the interactive starts (Telegram code, Hermes ping, Discord marker, dry-run request),
  the kv round-trip in `core`, and the bookkeeping keys under `onboarding:`. `reset()` deletes those keys.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import inspect
import json
import logging
import math
import os
import secrets
import time
from collections.abc import Callable
from typing import Any

from ..db import Repo
from ..models import Availability, MediaType, RequestSource
from ..models import RequestState as S
from ..sanitize import redact
from ..subtitles.paths import map_arr_path
from ..vpn import mask_ip
from .types import Check, DashboardContext, StepResult, StepSpec

log = logging.getLogger(__name__)

CHECK_TIMEOUT_S = 20.0  # per check, on top of each client's own HTTP timeouts
START_COOLDOWN_S = 30.0  # minimum gap between two interactive starts of the same step
TELEGRAM_CODE_TTL_S = 600
TELEGRAM_CODE_MAX_TRIES = 5
HERMES_PING_TEXT = "Onboarding test: reply 'Jellykeeperr link OK' to the owner."
TEST_REQUEST_TITLE = "Night of the Living Dead"
TEST_REQUEST_YEAR = 1968
ENV_FILE = "~/stacks/jellybot/.env"
STATUSES = frozenset({"locked", "todo", "waiting", "passed", "failed", "skipped"})

K_PROBE = "onboarding:probe"
K_TG_CODE = "onboarding:telegram:code"
K_TG_VERIFIED = "onboarding:telegram:verified"
K_HERMES_PINGED = "onboarding:hermes:pinged"
K_DISCORD_SINCE = "onboarding:discord:since"
K_DISCORD_LAST = "discord:last_interaction"  # written by bots/discord_bot.py on authorized interactions
K_DRYRUN_REQUEST = "onboarding:dryrun:request"


class StepError(Exception):
    """Maps to an HTTP status in routes.py."""

    def __init__(self, status: int, error: str):
        super().__init__(error)
        self.status = status
        self.error = error


# --- check helpers -----------------------------------------------------------------------

def _clean(text: str) -> str:
    # keep_paths: these texts are owner-facing and mention configured paths on purpose.
    return redact(text, keep_paths=True, limit=300)


def _pass(name: str, detail: str = "") -> Check:
    return Check(name=name, ok=True, detail=_clean(detail))


def _fail(name: str, detail: str, hint: str = "") -> Check:
    return Check(name=name, ok=False, detail=_clean(detail), hint=_clean(hint))


def _exc(name: str, hint: str, e: BaseException) -> Check:
    return Check(name=name, ok=False, detail=redact(f"{type(e).__name__}: {e}", limit=200), hint=_clean(hint))


async def _run(name: str, hint: str, fn: Callable[[], Any]) -> Check:
    """Run one check under a timeout; any exception becomes a failed Check."""
    try:
        out = fn()
        if inspect.isawaitable(out):
            out = await asyncio.wait_for(out, timeout=CHECK_TIMEOUT_S)
        return out
    except Exception as e:  # noqa: BLE001 - a broken check is a failed line, never a server error
        log.info("onboarding check %r raised %s", name, type(e).__name__)
        return _exc(name, hint, e)


def _verdict(checks: list[Check], ok_message: str) -> StepResult:
    failing = [c.name for c in checks if not c.ok]
    if failing:
        return StepResult(status="failed", checks=checks, message="Failing: " + ", ".join(failing))
    return StepResult(status="passed", checks=checks, message=ok_message)


def _failed_step(name: str, detail: str, hint: str, message: str) -> StepResult:
    return StepResult(status="failed", checks=[_fail(name, detail, hint)], message=message)


def _when(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts))


def _component(ctx: DashboardContext, name: str) -> dict:
    try:
        return dict(ctx.health.summary().get("components", {}).get(name, {}))
    except Exception:  # noqa: BLE001 - summary is best-effort
        return {}


# --- persistence -----------------------------------------------------------------------------

def _step_key(step_id: str) -> str:
    return f"onboarding:{step_id}"


async def _load(ctx: DashboardContext, step_id: str) -> StepResult | None:
    raw = await ctx.repo.kv_get(_step_key(step_id))
    if not raw:
        return None
    try:
        d = json.loads(raw)
        status = d["status"]
        if status not in STATUSES:
            return None
        return StepResult(status=status, checks=[Check(**c) for c in d.get("checks", [])],
                          message=str(d.get("message", "")), at=float(d.get("at", 0.0)))
    except (ValueError, KeyError, TypeError):
        return None


async def _save(ctx: DashboardContext, step_id: str, res: StepResult) -> None:
    await ctx.repo.kv_set(_step_key(step_id), json.dumps(res.to_dict()))


def _finished(res: StepResult | None) -> bool:
    return res is not None and res.status in ("passed", "skipped")


def _done(spec: StepSpec, res: StepResult | None) -> bool:
    """Required steps must pass; optional steps may pass or be skipped."""
    if res is None:
        return False
    return res.status == "passed" or (not spec.required and res.status == "skipped")


# --- core ------------------------------------------------------------------------------------

async def _db_probe(ctx: DashboardContext) -> Check:
    nonce = secrets.token_hex(8)
    await ctx.repo.kv_set(K_PROBE, nonce)
    if await ctx.repo.kv_get(K_PROBE) == nonce:
        return _pass("database", "kv write and read-back ok")
    return _fail("database", "read-back does not match", "The database did not return what it stored")


async def _went_live(ctx: DashboardContext) -> bool:
    """Dry-run OFF after a passed go-live step is the intended live state, not a misconfiguration."""
    if ctx.settings.dry_run:
        return False
    res = await _load(ctx, "golive")
    return res is not None and res.status == "passed"


async def _core_test(ctx: DashboardContext) -> StepResult:
    s = ctx.settings
    token = s.api_token.get_secret_value()
    live = await _went_live(ctx)
    checks: list[Check] = [
        await _run("database", "Check JELLYBOT_DB_PATH and that the data volume is writable",
                   lambda: _db_probe(ctx)),
        await _run("callback secret", "Restart Jellykeeperr so it generates the Telegram callback secret",
                   lambda: _pass("callback secret", "set") if ctx.core.callback_secret
                   else _fail("callback secret", "not set", "Restart Jellykeeperr; the secret is created at boot")),
        await _run("API token", "Set JELLYBOT_API_TOKEN to a random string of at least 16 characters",
                   lambda: _pass("API token", "set") if len(token) >= 16
                   else _fail("API token", f"{len(token)} characters", "Set JELLYBOT_API_TOKEN (16+ characters)")),
        await _run("dry-run", "Keep JELLYBOT_DRY_RUN=true while onboarding; it is switched off in the go-live step",
                   lambda: _pass("dry-run", "ON") if s.dry_run
                   else _pass("dry-run", "OFF (live; go-live passed)") if live
                   else _fail("dry-run", "OFF", "Set JELLYBOT_DRY_RUN=true in " + ENV_FILE + " while onboarding")),
        await _run("owner ids", "Set JELLYBOT_TELEGRAM_OWNER_USER_ID and JELLYBOT_TELEGRAM_OWNER_CHAT_ID",
                   lambda: _pass("owner ids", "configured")
                   if s.telegram_owner_user_id and s.telegram_owner_chat_id
                   else _fail("owner ids", "missing", "Set JELLYBOT_TELEGRAM_OWNER_USER_ID and "
                                                      "JELLYBOT_TELEGRAM_OWNER_CHAT_ID")),
    ]
    if s.discord_enabled and s.discord_token.get_secret_value():
        checks.append(await _run("discord guilds", "Set JELLYBOT_DISCORD_GUILD_IDS (the guild allowlist)",
                                 lambda: _pass("discord guilds", f"{len(s.discord_guild_ids)} allowed")
                                 if s.discord_guild_ids
                                 else _fail("discord guilds", "allowlist empty",
                                            "Set JELLYBOT_DISCORD_GUILD_IDS or disable Discord")))
    return _verdict(checks, "Core configuration is sane")


# --- telegram --------------------------------------------------------------------------------

def _digest(salt: str, code: str) -> str:
    return hashlib.sha256(f"{salt}:{code}".encode()).hexdigest()


def _code_record(raw: str | None) -> dict | None:
    if not raw:
        return None
    try:
        rec = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(rec, dict) or not {"salt", "h", "exp", "iat", "tries", "used"} <= rec.keys():
        return None
    return rec


def _tg_bot(ctx: DashboardContext) -> Any:
    return getattr(ctx.telegram, "bot", None) if ctx.telegram is not None else None


async def _tg_getme(ctx: DashboardContext) -> Check:
    bot = _tg_bot(ctx)
    if bot is None:
        return _fail("bot token", "Telegram bot is not configured",
                     "Set JELLYBOT_TELEGRAM_TOKEN in " + ENV_FILE + " and restart Jellykeeperr")
    get_me = getattr(bot, "get_me", None)
    if get_me is None:  # test doubles only; the real Bot always has get_me
        return _pass("bot token", "getMe not available")
    me = await get_me()
    return _pass("bot token", f"getMe ok (@{getattr(me, 'username', None) or '?'})")


async def _tg_verified(ctx: DashboardContext) -> Check:
    rec = _code_record(await ctx.repo.kv_get(K_TG_CODE))
    if rec is None:
        return _fail("owner verified", "no code sent yet", "Press 'Send verification code', then reply /verify <code>")
    raw_v = await ctx.repo.kv_get(K_TG_VERIFIED)
    try:
        verified = float(raw_v) if raw_v else None
    except ValueError:
        verified = None
    if verified is None or verified < float(rec["iat"]):
        return _fail("owner verified", "not verified with the latest code",
                     "In the owner Telegram chat send /verify <code> (valid 10 minutes)")
    return _pass("owner verified", f"verified at {_when(verified)}")


async def _telegram_test(ctx: DashboardContext) -> StepResult:
    s = ctx.settings
    checks = [
        await _run("bot token", "Set JELLYBOT_TELEGRAM_TOKEN and restart", lambda: _tg_getme(ctx)),
        await _run("owner ids", "Set JELLYBOT_TELEGRAM_OWNER_USER_ID and JELLYBOT_TELEGRAM_OWNER_CHAT_ID",
                   lambda: _pass("owner ids", "configured")
                   if s.telegram_owner_user_id and s.telegram_owner_chat_id
                   else _fail("owner ids", "missing", "Set both owner ids in " + ENV_FILE)),
        await _run("owner verified", "Send a verification code and reply /verify <code> in the owner chat",
                   lambda: _tg_verified(ctx)),
    ]
    return _verdict(checks, "Telegram owner chat is verified")


async def _telegram_start(ctx: DashboardContext) -> StepResult:
    s = ctx.settings
    tg = ctx.telegram
    if tg is None or _tg_bot(ctx) is None or not s.telegram_owner_chat_id:
        return _failed_step("send code", "Telegram bot or owner chat id is not configured",
                            "Set JELLYBOT_TELEGRAM_TOKEN and JELLYBOT_TELEGRAM_OWNER_CHAT_ID, then restart",
                            "Cannot send the code")
    code = f"{secrets.randbelow(10**6):06d}"
    salt = secrets.token_hex(8)
    now = time.time()
    rec = {"salt": salt, "h": _digest(salt, code), "exp": now + TELEGRAM_CODE_TTL_S, "iat": now,
           "tries": 0, "used": False}
    await ctx.repo.kv_set(K_TG_CODE, json.dumps(rec))
    try:
        await tg.send_alert(f"Jellykeeperr onboarding code: {code}. Reply /verify {code} in this chat.")
    except Exception as e:  # noqa: BLE001 - reported to the owner, the code stays unusable only after expiry
        return StepResult(status="failed", checks=[_exc("send code", "Telegram rejected the message; check the bot "
                                                                    "can message the owner chat", e)],
                          message="Could not send the code")
    return StepResult(status="waiting",
                      checks=[_pass("code sent", f"valid for {TELEGRAM_CODE_TTL_S // 60} minutes")],
                      message="Reply /verify <code> in the Telegram owner chat, then press Test.")


async def verify_telegram_code(repo: Repo, code: str) -> str:
    """Owner-only: check a code sent by `telegram_start`. Single use, expiring, and capped at 5 wrong tries.

    Returns the reply text for the Telegram chat. The submitted code is never echoed back.
    """
    code = (code or "").strip()
    async with repo.tx():
        rec = _code_record(await repo.kv_get(K_TG_CODE))
        if rec is None:
            return "No verification code is pending. Start the Telegram step in the dashboard first."
        if rec["used"]:
            return "That code was already used. Start a new one in the dashboard."
        now = time.time()
        if now >= float(rec["exp"]):
            return "That code has expired. Start a new one in the dashboard."
        if int(rec["tries"]) >= TELEGRAM_CODE_MAX_TRIES:
            return "Too many wrong codes. Start a new one in the dashboard."
        if not hmac.compare_digest(_digest(str(rec["salt"]), code).encode(), str(rec["h"]).encode()):
            rec["tries"] = int(rec["tries"]) + 1
            await repo.kv_set(K_TG_CODE, json.dumps(rec))
            await repo.audit("owner", "onboarding.telegram_bad_code")
            return "Wrong code."
        rec["used"] = True
        await repo.kv_set(K_TG_CODE, json.dumps(rec))
        await repo.kv_set(K_TG_VERIFIED, str(now))
        await repo.audit("owner", "onboarding.telegram_verified")
    return "Verified. Go back to the dashboard and press Test on the Telegram step."


# --- ai ----------------------------------------------------------------------------------------

async def _ai_test(ctx: DashboardContext) -> StepResult:
    s = ctx.settings
    if not s.lmstudio_enabled and not s.hermes_enabled:
        return StepResult(status="failed", checks=[_fail(
            "AI layer", "not configured", "Set JELLYBOT_LMSTUDIO_URL / JELLYBOT_HERMES_* to use it, or press Skip")],
            message="AI is not configured (optional): press Skip to continue without it")
    try:
        await asyncio.wait_for(ctx.health.check_once(), timeout=CHECK_TIMEOUT_S)
    except Exception as e:  # noqa: BLE001
        return StepResult(status="failed", checks=[_exc("health check", "Health monitor failed; see logs", e)],
                          message="Health check failed")
    state = ctx.health.state
    lm, hm = _component(ctx, "lmstudio"), _component(ctx, "hermes")
    checks = [
        Check(name="LM Studio", ok=bool(lm.get("ok")), detail=_clean(str(lm.get("detail", "not checked"))),
              hint=_clean(f"Start LM Studio at JELLYBOT_LMSTUDIO_URL and load {s.lmstudio_model_id} "
                          "(JELLYBOT_LMSTUDIO_MODEL_ID)")),
        Check(name="Hermes health", ok=bool(hm.get("ok")), detail=_clean(str(hm.get("detail", "not checked"))),
              hint="Hermes /health must answer 200 with status ok (JELLYBOT_HERMES_HEALTH_URL)"),
        Check(name="availability", ok=state is not Availability.OFFLINE, detail=_clean(state.value),
              hint="Fix the two checks above: while OFFLINE, problems arrive as plain alerts (and new requests are refused if JELLYBOT_AI_REQUIRED_FOR_REQUESTS=true)"),
    ]
    if state is Availability.OFFLINE:
        return StepResult(status="failed", checks=checks, message="AI is OFFLINE")
    return StepResult(status="passed", checks=checks, message=f"AI side is {state.public}")


# --- hermes --------------------------------------------------------------------------------------

def _hermes_configured(ctx: DashboardContext) -> Check:
    hermes = ctx.hermes
    if hermes is None or not hermes.configured:
        return _fail("webhook configured", "Hermes webhook URL or secret is missing",
                     "Set JELLYBOT_HERMES_WEBHOOK_URL and JELLYBOT_HERMES_WEBHOOK_SECRET (same secret as Hermes)")
    return _pass("webhook configured", "URL and secret set")


async def _hermes_test(ctx: DashboardContext) -> StepResult:
    raw = await ctx.repo.kv_get(K_HERMES_PINGED)
    hm = _component(ctx, "hermes")
    checks = [
        _hermes_configured(ctx),
        Check(name="Hermes health", ok=bool(hm.get("ok")), detail=_clean(str(hm.get("detail", "not checked"))),
              hint="Hermes /health must answer 200 with status ok (JELLYBOT_HERMES_HEALTH_URL)"),
        _pass("test ping", f"accepted at {_when(float(raw))}") if raw
        else _fail("test ping", "no ping sent yet", "Press 'Send test ping'"),
    ]
    return _verdict(checks, "Hermes accepted the test ping")


async def _hermes_start(ctx: DashboardContext) -> StepResult:
    if ctx.hermes is None or not ctx.hermes.configured:
        return _failed_step("webhook configured", "Hermes webhook URL or secret is missing",
                            "Set JELLYBOT_HERMES_WEBHOOK_URL and JELLYBOT_HERMES_WEBHOOK_SECRET",
                            "Hermes is not configured")
    try:
        ack = await asyncio.wait_for(ctx.hermes.chat(HERMES_PING_TEXT), timeout=CHECK_TIMEOUT_S)
    except Exception as e:  # noqa: BLE001
        return StepResult(status="failed", checks=[_exc("test ping", "Hermes did not answer", e)],
                          message="Ping failed")
    if not ack:
        return _failed_step("test ping", "Hermes did not accept the ping (unreachable, bad secret, ignored, or "
                                         "Jellykeeperr is OFFLINE)",
                            "Check Hermes is running and its webhook secret matches JELLYBOT_HERMES_WEBHOOK_SECRET",
                            "Ping not accepted")
    await ctx.repo.kv_set(K_HERMES_PINGED, str(time.time()))
    return StepResult(status="waiting", checks=[_pass("test ping", "accepted by Hermes")],
                      message="Check your Hermes chat for the reply, then press Test.")


# --- media ---------------------------------------------------------------------------------------

async def _arr_check(ctx: DashboardContext, key: str, name: str, env_hint: str) -> Check:
    client = ctx.clients.get(key)
    if client is None:
        return _fail(name, "not configured", f"Set {env_hint} in {ENV_FILE} and restart")
    h = await client.health()
    if not h.get("ok"):
        return _fail(name, f"unreachable ({h.get('error')})", f"Check {env_hint}; the service must answer its API")
    profile = await client.quality_profile_id()
    root = await client.root_folder_path()
    return _pass(name, f"version {h.get('version')}, profile {profile}, root {root}")


async def _simple_check(ctx: DashboardContext, key: str, name: str, env_hint: str, *, optional: bool) -> Check:
    client = ctx.clients.get(key)
    if client is None:
        if optional:
            return _pass(name, f"warning: not configured (optional; {env_hint})")
        return _fail(name, "not configured", f"Set {env_hint} in {ENV_FILE} and restart")
    try:
        h = await asyncio.wait_for(client.health(), timeout=CHECK_TIMEOUT_S)
    except Exception as e:
        if optional:
            return _pass(name, f"warning: {type(e).__name__}; optional service")
        raise
    if h.get("ok"):
        return _pass(name, f"version {h.get('version') or 'unknown'}")
    if optional:
        return _pass(name, f"warning: not reachable ({h.get('error')}); optional service")
    return _fail(name, f"unreachable ({h.get('error')})", f"Check {env_hint}; the service must answer its API")


VPN_FAIL_HINT = ("Check the VPN container that qBittorrent runs behind (e.g. gluetun): the tunnel must be up and its "
                 "exit IP must differ from your home IP")


def _vpn_ok_detail(st: Any) -> str:
    home = "differs from home IP" if st.home_ip else "home IP unknown"
    return f"tunnel connected, exit {mask_ip(st.vpn_ip)}; {home}; qBittorrent and Prowlarr share it"


async def _vpn_check(ctx: DashboardContext) -> Check:
    name = "VPN protection"
    monitor = ctx.clients.get("vpn_monitor")
    if monitor is None or not monitor.configured:
        return _fail(name, "not configured",
                     "Set JELLYBOT_QBIT_URL (qBittorrent shares gluetun's network) and keep "
                     "JELLYBOT_VPN_CHECK_ENABLED=true")
    st = await monitor.check(label="onboarding")  # a fresh, live check every time the owner presses Test
    if st.ok:
        return _pass(name, _vpn_ok_detail(st))
    return _fail(name, "; ".join(st.reasons) or "VPN check failed", VPN_FAIL_HINT)


async def _media_test(ctx: DashboardContext) -> StepResult:
    checks = [
        await _run("Radarr", "Set JELLYBOT_RADARR_URL and JELLYBOT_RADARR_API_KEY",
                   lambda: _arr_check(ctx, "radarr", "Radarr", "JELLYBOT_RADARR_URL and JELLYBOT_RADARR_API_KEY")),
        await _run("Sonarr", "Set JELLYBOT_SONARR_URL and JELLYBOT_SONARR_API_KEY",
                   lambda: _arr_check(ctx, "sonarr", "Sonarr", "JELLYBOT_SONARR_URL and JELLYBOT_SONARR_API_KEY")),
        await _run("qBittorrent", "Set JELLYBOT_QBIT_URL, JELLYBOT_QBIT_USERNAME, JELLYBOT_QBIT_PASSWORD",
                   lambda: _simple_check(ctx, "qbittorrent", "qBittorrent",
                                         "JELLYBOT_QBIT_URL, JELLYBOT_QBIT_USERNAME, JELLYBOT_QBIT_PASSWORD",
                                         optional=False)),
        await _run("Jellyfin", "Set JELLYFIN_URL and JELLYBOT_JELLYFIN_API_KEY",
                   lambda: _simple_check(ctx, "jellyfin", "Jellyfin",
                                         "JELLYBOT_JELLYFIN_URL and JELLYBOT_JELLYFIN_API_KEY", optional=False)),
        await _run("Prowlarr", "Set JELLYBOT_PROWLARR_URL and JELLYBOT_PROWLARR_API_KEY",
                   lambda: _simple_check(ctx, "prowlarr", "Prowlarr",
                                         "JELLYBOT_PROWLARR_URL and JELLYBOT_PROWLARR_API_KEY", optional=False)),
        await _run("VPN protection", "Set JELLYBOT_QBIT_URL; see the VPN section of .env.example",
                   lambda: _vpn_check(ctx)),
    ]
    return _verdict(checks, "Media services are reachable and downloads go through the VPN")


# --- discord (optional) --------------------------------------------------------------------------

def _discord_configured(ctx: DashboardContext) -> bool:
    return ctx.discord is not None and bool(ctx.settings.discord_token.get_secret_value())


def _discord_connected(ctx: DashboardContext) -> Check:
    client = getattr(ctx.discord, "client", None)
    is_ready = getattr(client, "is_ready", None)
    if not callable(is_ready):
        return _pass("connected", "not checked (test double)")
    if not is_ready():
        return _fail("connected", "bot is not connected yet",
                     "Check JELLYBOT_DISCORD_TOKEN; the bot connects a few seconds after start")
    get_guild = getattr(client, "get_guild", None)
    if callable(get_guild):
        missing = [g for g in ctx.settings.discord_guild_ids if get_guild(g) is None]
        if missing:
            return _fail("connected", f"{len(missing)} allowed guild(s) not visible",
                         "Invite the bot to the guild and check JELLYBOT_DISCORD_GUILD_IDS")
    return _pass("connected", "bot connected")


async def _discord_test(ctx: DashboardContext) -> StepResult:
    if not _discord_configured(ctx):
        return _failed_step("bot configured", "Discord is not configured",
                            "Set JELLYBOT_DISCORD_TOKEN and JELLYBOT_DISCORD_GUILD_IDS, or skip this optional step",
                            "Discord is not configured")
    connected = await _run("connected", "Check the Discord token and guild ids", lambda: _discord_connected(ctx))
    if not connected.ok:
        return StepResult(status="failed", checks=[connected], message="Discord is not connected")
    since_raw = await ctx.repo.kv_get(K_DISCORD_SINCE)
    if not since_raw:
        return StepResult(status="waiting",
                          checks=[connected, _fail("slash command", "check not started", "Press 'Start Discord check'")],
                          message="Press 'Start Discord check' first")
    last_raw = await ctx.repo.kv_get(K_DISCORD_LAST)
    if last_raw and float(last_raw) > float(since_raw):
        return _verdict([connected, _pass("slash command", f"authorized interaction at {_when(float(last_raw))}")],
                        "Discord answers authorized commands")
    return StepResult(
        status="waiting",
        checks=[connected, _fail("slash command", "no authorized interaction since the check started",
                                 "Run /jellystatus in your Discord channel")],
        message="Run /jellystatus in your Discord channel, then press Test.",
    )


async def _discord_start(ctx: DashboardContext) -> StepResult:
    if not _discord_configured(ctx):
        return _failed_step("bot configured", "Discord is not configured", "Set JELLYBOT_DISCORD_TOKEN",
                            "Discord is not configured")
    await ctx.repo.kv_set(K_DISCORD_SINCE, str(time.time()))
    return StepResult(status="waiting", checks=[_pass("check started", "marker set")],
                      message="Run /jellystatus in your Discord channel, then press Test.")


# --- subtitles (optional) ------------------------------------------------------------------------

async def _opensubs_login(ctx: DashboardContext) -> Check:
    client = ctx.clients.get("opensubtitles")
    if client is None:
        return _fail("OpenSubtitles", "not configured",
                     "Set JELLYBOT_OPENSUBTITLES_API_KEY and the account, or skip this optional step")
    token = await client.login()
    if not token:
        return _fail("OpenSubtitles", "no account configured",
                     "Set JELLYBOT_OPENSUBTITLES_USERNAME and JELLYBOT_OPENSUBTITLES_PASSWORD")
    remaining = getattr(client, "remaining", None)
    quota = f"{remaining} downloads left" if remaining is not None else "quota shown after the first download"
    return _pass("OpenSubtitles", f"login ok, {quota}")


def _media_root_check(ctx: DashboardContext) -> Check:
    root = ctx.settings.media_root
    if not os.path.isdir(root) or not os.access(root, os.R_OK):
        return _fail("media root", f"{root} is not a readable directory",
                     "Mount the library into the container and set JELLYBOT_MEDIA_ROOT")
    return _pass("media root", f"{root} readable")


def _mount_mode_check(ctx: DashboardContext) -> Check:
    root = ctx.settings.media_root
    if os.path.isdir(root) and os.access(root, os.W_OK):
        return _pass("mount mode", "read-write")
    return _pass("mount mode", "warning: read-only (subtitle writes would fail)")


async def _sample_movie_check(ctx: DashboardContext) -> Check:
    client = ctx.clients.get("radarr")
    if client is None:
        return _pass("sample movie", "warning: Radarr not configured; nothing to map")
    movies = await client.get("/api/v3/movie")
    if not isinstance(movies, list):
        return _pass("sample movie", "warning: unexpected Radarr response; nothing checked")
    for movie in movies[:50]:
        if not isinstance(movie, dict) or not movie.get("hasFile"):
            continue
        arr_path = (movie.get("movieFile") or {}).get("path")
        if not isinstance(arr_path, str):
            continue
        try:
            mapped = map_arr_path(arr_path, ctx.settings.media_path_map)
        except Exception as e:  # noqa: BLE001 - mapping problems are a warning here
            return _pass("sample movie", f"warning: cannot map Radarr path ({type(e).__name__})")
        if os.path.exists(mapped):
            return _pass("sample movie", f"found {mapped}")
        return _pass("sample movie", f"warning: {mapped} not found; check JELLYBOT_MEDIA_PATH_MAP")
    return _pass("sample movie", "no movie with a file yet; nothing to check")


async def _bazarr_check(ctx: DashboardContext) -> Check:
    client = ctx.clients.get("bazarr")
    if client is None:
        return _pass("Bazarr (optional)", "not configured")
    try:
        await client.get("/api/system/status")
    except Exception as e:  # noqa: BLE001 - optional service: warning only
        return _pass("Bazarr (optional)", f"warning: {type(e).__name__}")
    return _pass("Bazarr (optional)", "reachable")


async def _subtitles_test(ctx: DashboardContext) -> StepResult:
    checks = [
        await _run("OpenSubtitles", "Set JELLYBOT_OPENSUBTITLES_API_KEY and the account, or skip",
                   lambda: _opensubs_login(ctx)),
        await _run("media root", "Mount the library and set JELLYBOT_MEDIA_ROOT", lambda: _media_root_check(ctx)),
        await _run("mount mode", "Check the mount", lambda: _mount_mode_check(ctx)),
        await _run("sample movie", "Check Radarr and JELLYBOT_MEDIA_PATH_MAP", lambda: _sample_movie_check(ctx)),
        await _run("Bazarr (optional)", "Check JELLYBOT_BAZARR_URL", lambda: _bazarr_check(ctx)),
    ]
    return _verdict(checks, "Subtitle sources and media mount look right")


# --- dry-run test request ------------------------------------------------------------------------

async def _dryrun_start(ctx: DashboardContext) -> StepResult:
    if not ctx.settings.dry_run:
        return _failed_step("dry-run", "Dry-run is OFF: refusing to create a test request",
                            "Set JELLYBOT_DRY_RUN=true first; the test must never grab a release",
                            "Refused: dry-run is OFF")
    try:
        res = await asyncio.wait_for(ctx.core.submit_request(
            source=RequestSource.TELEGRAM, idempotency_key=f"onboarding:{int(time.time())}",
            requester_id="owner", requester_name="Onboarding test", media_type=MediaType.MOVIE,
            title=TEST_REQUEST_TITLE, year=TEST_REQUEST_YEAR, season=None, enforce_availability=True,
        ), timeout=CHECK_TIMEOUT_S)
    except Exception as e:  # noqa: BLE001
        return StepResult(status="failed", checks=[_exc("test request", "Could not create the request", e)],
                          message="Test request failed")
    if res.request is None:
        return _failed_step("test request", res.message, "Fix the reason above and try again",
                            "Test request not created")
    await ctx.repo.kv_set(K_DRYRUN_REQUEST, res.request.public_id)
    return StepResult(status="waiting",
                      checks=[_pass("test request", f"{res.request.public_id} created: {res.message}")],
                      message="Approve the torrent card in Telegram, then press Test.")


# The test passes once the request reaches an owner decision (AWAITING_EXCEPTION) or ends in the dry-run FAILED
# state (approved, then GRABBING declined to grab). Until then the owner still has to act in Telegram.
_WAITING_STATES = frozenset({S.RESOLVING.value, S.SEARCHING.value, S.AWAITING_APPROVAL.value, S.GRABBING.value})


async def _dryrun_test(ctx: DashboardContext) -> StepResult:
    checks: list[Check] = []
    if not ctx.settings.dry_run and not await _went_live(ctx):
        checks.append(_fail("dry-run", "OFF", "Refused: set JELLYBOT_DRY_RUN=true"))
    pid = await ctx.repo.kv_get(K_DRYRUN_REQUEST)
    if not pid:
        checks.append(_fail("test request", "not created yet", "Press 'Create test request'"))
        return StepResult(status="waiting", checks=checks, message="Create the test request first")
    req = await ctx.repo.get_by_public_id(pid)
    if req is None:
        checks.append(_fail("test request", f"{pid} no longer exists", "Press 'Create test request' again"))
        return StepResult(status="failed", checks=checks, message="Test request is gone")
    state, code = req.state, req.error_code or ""
    label = f"{pid}: {state}" + (f" ({code})" if code else "")
    if state == S.AWAITING_EXCEPTION.value or (state == S.FAILED.value and code in
                                               ("dry_run", "not_found", "already_available")):
        checks.append(_pass("pipeline", label))
        return _verdict(checks, "The test request went through Telegram approval and the pipeline")
    if state in _WAITING_STATES:
        checks.append(_fail("pipeline", label, "Approve the torrent card in Telegram"))
        return StepResult(status="waiting", checks=checks, message="Approve the torrent card in Telegram")
    checks.append(_fail("pipeline", label, f"Check /status {pid} in Telegram; create a new request to retry"))
    return StepResult(status="failed", checks=checks, message=f"Test request ended as {state}")


# --- go-live summary -----------------------------------------------------------------------------

async def _golive_test(ctx: DashboardContext) -> StepResult:
    pending: list[str] = []
    for spec in STEPS[:-1]:
        if not _done(spec, await _load(ctx, spec.id)):
            pending.append(spec.title)
    checks: list[Check] = []
    if pending:
        checks.append(_fail("earlier steps", "not finished: " + ", ".join(pending), "Finish the steps above first"))
    else:
        checks.append(_pass("earlier steps", "all required steps passed; optional ones passed or skipped"))
    checks.append(_pass("Dry-run mode", "ON" if ctx.settings.dry_run else "OFF"))
    if pending:
        return StepResult(status="failed", checks=checks, message="Earlier steps are not finished")
    return StepResult(status="passed", checks=checks, message="Ready. See the go-live instructions.")


# --- step registry -------------------------------------------------------------------------------

STEPS: list[StepSpec] = [
    StepSpec(
        id="core", title="Core configuration", required=True,
        description="Database, API token, dry-run mode and owner ids.",
        instructions=(
            "Set JELLYBOT_DB_PATH to a file on a writable data volume.",
            "Set JELLYBOT_API_TOKEN to a random string of at least 16 characters.",
            "Keep JELLYBOT_DRY_RUN=true while onboarding.",
            "Set JELLYBOT_TELEGRAM_OWNER_USER_ID and JELLYBOT_TELEGRAM_OWNER_CHAT_ID.",
            f"Edit {ENV_FILE}, then run scripts/stack.sh up.",
        ),
        test=_core_test,
    ),
    StepSpec(
        id="telegram", title="Owner Telegram bot", required=True,
        description="The bot can reach you, and you have proven the owner chat with a code.",
        instructions=(
            "Create the bot with BotFather and set JELLYBOT_TELEGRAM_TOKEN.",
            "Press 'Send verification code'.",
            "In the owner chat with the bot, send /verify <code>.",
            "Press Test.",
        ),
        test=_telegram_test, start=_telegram_start, start_label="Send verification code",
    ),
    StepSpec(
        id="ai", title="AI availability (optional)", required=False,
        description="LM Studio serves the configured model and Hermes answers its health check.",
        instructions=(
            "Optional: without it, problems are reported as plain Telegram alerts. Press Skip to run without AI.",
            "Start LM Studio and load the model named by JELLYBOT_LMSTUDIO_MODEL_ID.",
            "Check JELLYBOT_LMSTUDIO_URL and JELLYBOT_HERMES_HEALTH_URL.",
            "Press Test.",
        ),
        test=_ai_test,
    ),
    StepSpec(
        id="hermes", title="Hermes link (optional)", required=False,
        description="A signed test message reaches Hermes and Hermes accepts it.",
        instructions=(
            "Optional: Hermes explains problems in plain language. Press Skip to run without it.",
            "Hermes needs the same webhook secret as JELLYBOT_HERMES_WEBHOOK_SECRET.",
            "Press 'Send test ping'. Hermes replies in its own chat.",
            "Press Test.",
        ),
        test=_hermes_test, start=_hermes_start, start_label="Send test ping",
    ),
    StepSpec(
        id="media", title="Media services", required=True,
        description="Radarr, Sonarr, Prowlarr, qBittorrent and Jellyfin answer, and the VPN check passes: "
                    "qBittorrent's tunnel is connected and its IP is not this host's home IP.",
        instructions=(
            "Set JELLYBOT_RADARR_URL and JELLYBOT_RADARR_API_KEY.",
            "Set JELLYBOT_SONARR_URL and JELLYBOT_SONARR_API_KEY.",
            "Set JELLYBOT_QBIT_URL, JELLYBOT_QBIT_USERNAME and JELLYBOT_QBIT_PASSWORD.",
            "Set JELLYBOT_JELLYFIN_URL and JELLYBOT_JELLYFIN_API_KEY.",
            "Set JELLYBOT_PROWLARR_URL and JELLYBOT_PROWLARR_API_KEY (Prowlarr shares gluetun's network).",
            "Press Test.",
        ),
        test=_media_test,
    ),
    StepSpec(
        id="discord", title="Discord (optional)", required=False,
        description="Slash commands answer an authorized user in an allowed guild.",
        instructions=(
            "Set JELLYBOT_DISCORD_TOKEN and JELLYBOT_DISCORD_GUILD_IDS, or skip this step.",
            "Press 'Start Discord check'.",
            "In your Discord server run /jellystatus.",
            "Press Test.",
        ),
        test=_discord_test, start=_discord_start, start_label="Start Discord check",
    ),
    StepSpec(
        id="subtitles", title="Subtitles (optional)", required=False,
        description="OpenSubtitles login, media mount and one sample path. Warnings never block.",
        instructions=(
            "Set JELLYBOT_OPENSUBTITLES_API_KEY and the account, or skip this step.",
            "Mount the media library and set JELLYBOT_MEDIA_ROOT and JELLYBOT_MEDIA_PATH_MAP.",
            "Press Test.",
        ),
        test=_subtitles_test,
    ),
    StepSpec(
        id="dryrun", title="Dry-run test request", required=True,
        description="A test request goes through your Telegram approval and the pipeline, without grabbing anything.",
        instructions=(
            "Press 'Create test request'.",
            "Approve the torrent card in Telegram (Approve button). Dry run then stops before grabbing.",
            "Press Test.",
        ),
        test=_dryrun_test, start=_dryrun_start, start_label="Create test request",
    ),
    StepSpec(
        id="golive", title="Go-live check", required=True,
        description="Summary of the steps above. Going live is a settings change you make yourself.",
        instructions=(
            "When every step above has passed, this dashboard is ready.",
            f"To go live, edit {ENV_FILE} and set JELLYBOT_DRY_RUN=false.",
            "Then run scripts/stack.sh up. This page never changes settings.",
        ),
        test=_golive_test,
    ),
]

_BY_ID: dict[str, StepSpec] = {s.id: s for s in STEPS}


# --- public API ----------------------------------------------------------------------------------

def _spec(step_id: str) -> StepSpec:
    spec = _BY_ID.get(step_id)
    if spec is None:
        raise StepError(404, "unknown step")
    return spec


def _step_view(spec: StepSpec, status: str, res: StepResult | None) -> dict[str, Any]:
    return {
        "id": spec.id, "title": spec.title, "description": spec.description,
        "instructions": list(spec.instructions), "required": spec.required, "status": status,
        "start_label": spec.start_label, "result": res.to_dict() if res is not None else None,
    }


async def view(ctx: DashboardContext) -> dict:
    """Read-only: statuses are computed from stored results, sequentially."""
    steps: list[dict[str, Any]] = []
    unlocked = True
    current: str | None = None
    complete = True
    for spec in STEPS:
        res = await _load(ctx, spec.id)
        if not _done(spec, res):
            complete = False
        status = "locked" if not unlocked else ("todo" if res is None else res.status)
        if unlocked and status not in ("passed", "skipped") and current is None:
            current = spec.id
        steps.append(_step_view(spec, status, res))
        unlocked = unlocked and _finished(res)
    return {"complete": complete, "current": current, "steps": steps}


async def is_complete(ctx: DashboardContext) -> bool:
    return bool((await view(ctx))["complete"])


async def _require_unlocked(ctx: DashboardContext, step_id: str) -> StepSpec:
    spec = _spec(step_id)
    position = [s.id for s in STEPS].index(spec.id)
    for earlier in STEPS[:position]:
        if not _finished(await _load(ctx, earlier.id)):
            raise StepError(409, f"finish '{earlier.id}' first")
    return spec


async def _step_view_for(ctx: DashboardContext, spec: StepSpec) -> dict[str, Any]:
    res = await _load(ctx, spec.id)
    return _step_view(spec, "todo" if res is None else res.status, res)


async def run_test(ctx: DashboardContext, step_id: str) -> dict[str, Any]:
    spec = await _require_unlocked(ctx, step_id)
    try:
        res = await spec.test(ctx)
    except Exception as e:  # noqa: BLE001 - steps guard their own checks; this is a last resort
        log.info("onboarding step %s raised %s", spec.id, type(e).__name__)
        res = StepResult(status="failed", checks=[_exc(spec.id, "See the Jellykeeperr log", e)], message="Step failed")
    await _save(ctx, spec.id, res)
    return await _step_view_for(ctx, spec)


async def run_start(ctx: DashboardContext, step_id: str) -> dict[str, Any]:
    spec = await _require_unlocked(ctx, step_id)
    if spec.start is None:
        raise StepError(400, "this step has no interactive start")
    # Cooldown: a Hermes start runs the LLM and a Telegram start sends a message; no rapid repeats.
    key = f"onboarding:{spec.id}:started_at"
    now = time.time()
    last_raw = await ctx.repo.kv_get(key)
    if last_raw:
        try:
            elapsed = now - float(last_raw)
        except ValueError:
            elapsed = START_COOLDOWN_S
        if elapsed < START_COOLDOWN_S:
            raise StepError(429, f"wait {math.ceil(START_COOLDOWN_S - elapsed)} s before starting again")
    await ctx.repo.kv_set(key, str(now))
    try:
        res = await spec.start(ctx)
    except Exception as e:  # noqa: BLE001
        log.info("onboarding start %s raised %s", spec.id, type(e).__name__)
        res = _failed_step(spec.id, f"{type(e).__name__}", "See the Jellykeeperr log", "Start failed")
    if res.status == "failed":
        # Nothing was sent (no message, no LLM run): let the owner retry immediately after fixing config.
        await ctx.repo.kv_set(key, "")
    await _save(ctx, spec.id, res)
    return await _step_view_for(ctx, spec)


async def skip(ctx: DashboardContext, step_id: str) -> dict[str, Any]:
    spec = await _require_unlocked(ctx, step_id)
    if spec.required:
        raise StepError(400, "required steps cannot be skipped")
    await _save(ctx, spec.id, StepResult(status="skipped", checks=[], message="Skipped by the owner"))
    return await _step_view_for(ctx, spec)


async def reset(ctx: DashboardContext) -> None:
    """Forget every onboarding result and marker (kv keys under `onboarding:`)."""
    async with ctx.repo.tx():
        await ctx.repo.conn.execute("DELETE FROM kv WHERE k LIKE 'onboarding:%'")
