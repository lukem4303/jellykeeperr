"""Owner dashboard backend: auth, sessions, CSRF, static whitelist, onboarding steps, /metrics, and the
Telegram /verify and Discord marker hooks. No network: every external service is a fake."""

from __future__ import annotations

import json
import re
import sys
import time
import types
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from starlette.applications import Starlette

from jellybot import db
from jellybot.api import app as api_app
from jellybot.bots.discord_bot import Caller, DiscordBot
from jellybot.bots.telegram_bot import TelegramBot
from jellybot.core import Core
from jellybot.dashboard import auth as auth_mod
from jellybot.dashboard import onboarding
from jellybot.dashboard import routes as routes_mod
from jellybot.dashboard.types import DashboardContext, StepResult, Widget
from jellybot.models import Availability
from jellybot.models import RequestState as S

TOKEN = "dash-token-0123456789"  # 21 characters
API_TOKEN = "api-token-0123456789abcdef"
AUTH = {"Authorization": f"Bearer {API_TOKEN}"}
ISO = "http://dash.test"


# --- fakes ---------------------------------------------------------------------------------

class FakeHealth:
    def __init__(self, state: Availability = Availability.ONLINE, *, lm_ok: bool = True, hermes_ok: bool = True):
        self.state = state
        self.components = {
            "lmstudio": {"ok": lm_ok, "detail": "model loaded" if lm_ok else "model not loaded"},
            "hermes": {"ok": hermes_ok, "detail": "ok" if hermes_ok else "unreachable: ConnectError"},
        }
        self.checks = 0

    async def check_once(self) -> Availability:
        self.checks += 1
        return self.state

    def summary(self) -> dict:
        return {"availability": self.state.value, "components": self.components}


class FakeTGBot:
    async def get_me(self) -> SimpleNamespace:
        return SimpleNamespace(username="jellybot_test")


class FakeTelegram:
    def __init__(self, bot: Any = None):
        self.bot = FakeTGBot() if bot is None else bot
        self.alerts: list[str] = []

    async def send_alert(self, text: str, *, request: Any = None) -> None:
        self.alerts.append(text)


class FakeHermes:
    def __init__(self, *, accept: bool = True, configured: bool = True):
        self.accept = accept
        self.configured = configured
        self.texts: list[str] = []

    async def chat(self, text: str) -> str | None:
        self.texts.append(text)
        return "Forwarded to Hermes" if self.accept else None


class FakeDiscordClient:
    def __init__(self, *, ready: bool = True, guilds: tuple[int, ...] = (42,)):
        self._ready = ready
        self._guilds = set(guilds)

    def is_ready(self) -> bool:
        return self._ready

    def get_guild(self, gid: int) -> object | None:
        return object() if gid in self._guilds else None


class FakeDiscord:
    def __init__(self, client: FakeDiscordClient | None = None):
        self.client = client or FakeDiscordClient()


class FakeService:
    """Stands in for a media client (radarr, sonarr, qbittorrent, jellyfin, prowlarr)."""

    def __init__(self, *, ok: bool = True, error: str | None = None, movies: list | None = None):
        self.ok = ok
        self.error = error
        self.movies = movies or []

    async def health(self) -> dict:
        return {"ok": self.ok, "version": "9.9.9" if self.ok else None, "error": self.error}

    async def quality_profile_id(self) -> int:
        return 7

    async def root_folder_path(self) -> str:
        return "/movies"

    async def get(self, path: str, **kw: Any) -> Any:
        assert path == "/api/v3/movie", path
        return self.movies

    async def login(self) -> str:  # OpenSubtitles stand-in
        return "jwt"

    remaining = None


def _settings(base, **kw):
    """Copy of the conftest `settings` fixture with overrides; secrets are wrapped for pydantic."""
    for name in ("dashboard_token", "api_token", "discord_token"):
        if name in kw and isinstance(kw[name], str):
            kw[name] = SecretStr(kw[name])
    return base.model_copy(update=kw)


@dataclass
class Env:
    settings: Any
    repo: db.Repo
    core: Core
    health: FakeHealth
    hermes: FakeHermes
    telegram: FakeTelegram | None
    discord: FakeDiscord | None
    ctx: DashboardContext
    http: httpx.AsyncClient
    app: Starlette


@pytest.fixture
async def make_env(settings):
    conns: list = []
    https: list = []

    async def _make(*, token: str = TOKEN, clients: dict | None = None, health: FakeHealth | None = None,
                    hermes: FakeHermes | None = None, telegram: Any = "default", discord: Any = None,
                    **kw: Any) -> Env:
        s = _settings(settings, **{"dashboard_token": token, "api_token": API_TOKEN, "discord_enabled": False, "lmstudio_url": "http://lmstudio.test:1234",
                                 "lmstudio_model_id": "model-x", "hermes_webhook_url": "http://hermes.test/webhooks/jellybot",
                                 "hermes_health_url": "http://hermes.test/health", **kw})
        conn = await db.connect(s.db_path)
        conns.append(conn)
        repo = db.Repo(conn)
        health = health or FakeHealth()
        core = Core(s, repo, health)
        core.set_callback_secret(b"k" * 32)
        hermes = hermes or FakeHermes()
        tg = FakeTelegram() if telegram == "default" else telegram
        ctx = DashboardContext(core=core, clients=clients or {}, health=health, hermes=hermes, telegram=tg,
                               discord=discord)
        app = api_app.create_app(core, dashboard=ctx)
        http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ISO)
        https.append(http)
        return Env(s, repo, core, health, hermes, tg, discord, ctx, http, app)

    yield _make
    for h in https:
        await h.aclose()
    for c in conns:
        await c.close()


async def login(env: Env, token: str = TOKEN) -> str:
    r = await env.http.post("/ui/api/login", json={"token": token})
    assert r.status_code == 200, r.text
    return r.json()["csrf"]


async def mark(env: Env, step_id: str, status: str = "passed") -> None:
    res = StepResult(status=status, checks=[], message="marked by test")
    await env.repo.kv_set(f"onboarding:{step_id}", json.dumps(res.to_dict()))


async def mark_ready(env: Env) -> None:
    """Everything except the go-live check passed; optional steps skipped."""
    for step in ("core", "telegram", "ai", "hermes", "media", "dryrun"):
        await mark(env, step)
    await mark(env, "discord", "skipped")
    await mark(env, "subtitles", "skipped")


async def audit_count(repo: db.Repo, action: str) -> int:
    cur = await repo.conn.execute("SELECT COUNT(*) AS n FROM audit WHERE action=?", (action,))
    return int((await cur.fetchone())["n"])


# --- disabled / login / cookies / throttling ----------------------------------------------------

@pytest.mark.parametrize("token", ["", "short-token"])
async def test_dashboard_disabled_when_token_empty_or_short(make_env, token):
    env = await make_env(token=token)
    for method, path in (("GET", "/ui/"), ("GET", "/ui/api/session"), ("POST", "/ui/api/login"),
                         ("GET", "/ui/static/app.js"), ("GET", "/ui/api/onboarding")):
        r = await env.http.request(method, path, json={"token": token})
        assert r.status_code == 404, (method, path)


async def test_login_sets_hardened_cookie_and_returns_csrf(make_env):
    env = await make_env()
    r = await env.http.post("/ui/api/login", json={"token": TOKEN})
    assert r.status_code == 200
    csrf = r.json()["csrf"]
    assert len(csrf) >= 32
    parts = [p.strip().lower() for p in r.headers["set-cookie"].split(";")]
    assert parts[0].startswith("jb_session=")
    for flag in ("httponly", "samesite=strict", "path=/ui", "max-age=43200"):
        assert flag in parts, flag
    assert "secure" not in parts  # contract: plain HTTP on LAN or SSH tunnel
    assert r.headers["cache-control"] == "no-store"
    assert await audit_count(env.repo, "dashboard.login_ok") == 1


async def test_login_wrong_token_is_401_and_audited(make_env):
    env = await make_env()
    r = await env.http.post("/ui/api/login", json={"token": "x" * 21})
    assert r.status_code == 401
    assert "set-cookie" not in r.headers
    assert await audit_count(env.repo, "dashboard.login_failed") == 1


async def test_login_throttled_after_ten_failures(make_env):
    env = await make_env()
    for _ in range(10):
        assert (await env.http.post("/ui/api/login", json={"token": "wrong-wrong-wrong"})).status_code == 401
    # Blocked: even the right token gets 429 until the window passes.
    assert (await env.http.post("/ui/api/login", json={"token": TOKEN})).status_code == 429


async def test_login_rejects_oversized_body(make_env):
    env = await make_env()
    r = await env.http.post("/ui/api/login", content=b"x" * 5000, headers={"Content-Type": "application/json"})
    assert r.status_code == 413


async def test_session_requires_cookie_then_reports_state(make_env):
    env = await make_env()
    assert (await env.http.get("/ui/api/session")).status_code == 401
    csrf = await login(env)
    r = await env.http.get("/ui/api/session")
    assert r.status_code == 200
    body = r.json()
    assert body["authenticated"] is True
    assert body["csrf"] == csrf
    assert body["onboarding_complete"] is False
    assert body["dry_run"] is True
    assert body["version"]


async def test_post_under_api_requires_csrf(make_env):
    env = await make_env()
    csrf = await login(env)
    url = "/ui/api/onboarding/core/test"
    assert (await env.http.post(url)).status_code == 403  # no header
    assert (await env.http.post(url, headers={"X-Jellybot-CSRF": "nope"})).status_code == 403
    assert (await env.http.post(url, headers={"X-Jellybot-CSRF": csrf})).status_code == 200


async def test_logout_needs_csrf_and_drops_session(make_env):
    env = await make_env()
    csrf = await login(env)
    assert (await env.http.post("/ui/api/logout")).status_code == 403
    assert (await env.http.post("/ui/api/logout", headers={"X-Jellybot-CSRF": csrf})).status_code == 200
    assert (await env.http.get("/ui/api/session")).status_code == 401


async def test_security_headers_on_every_ui_response(make_env):
    env = await make_env()
    await login(env)
    for path in ("/ui/api/session", "/ui/nope", "/ui/api/onboarding"):
        r = await env.http.get(path)
        assert r.headers["cache-control"] == "no-store", path
        assert r.headers["x-content-type-options"] == "nosniff", path
        assert r.headers["referrer-policy"] == "no-referrer", path
        csp = r.headers["content-security-policy"]
        assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp and "script-src 'self'" in csp


async def test_static_whitelist(make_env, tmp_path, monkeypatch):
    static = tmp_path / "static"
    static.mkdir()
    for name in ("index.html", "app.js", "app.css", "config.py"):
        (static / name).write_text(f"// {name}")
    monkeypatch.setattr(routes_mod, "STATIC_DIR", static)
    env = await make_env()
    await login(env)
    assert (await env.http.get("/ui/")).status_code == 200
    assert (await env.http.get("/ui/static/app.js")).status_code == 200
    assert (await env.http.get("/ui/static/app.css")).headers["content-type"].startswith("text/css")
    assert (await env.http.get("/ui/static/config.py")).status_code == 404
    assert (await env.http.get("/ui/static/..%2Fconfig.py")).status_code == 404
    assert (await env.http.get("/ui/static/%2e%2e%2fconfig.py")).status_code == 404
    assert (await env.http.get("/ui/static/missing.js")).status_code == 404


async def test_missing_static_file_is_404(make_env, tmp_path, monkeypatch):
    monkeypatch.setattr(routes_mod, "STATIC_DIR", tmp_path / "empty")
    env = await make_env()
    assert (await env.http.get("/ui/")).status_code == 404
    assert (await env.http.get("/ui/static/app.js")).status_code == 404


def test_session_store_expires_and_is_bounded():
    now = [1000.0]
    store = auth_mod.SessionStore(ttl_s=10, clock=lambda: now[0])
    sid, _ = store.create()
    assert store.get(sid) is not None
    now[0] += 11
    assert store.get(sid) is None
    assert len(store) == 0

    store = auth_mod.SessionStore(ttl_s=1000, clock=lambda: now[0])
    sids = [store.create()[0] for _ in range(auth_mod.MAX_SESSIONS + 1)]
    assert len(store) == auth_mod.MAX_SESSIONS
    assert store.get(sids[0]) is None  # oldest evicted
    assert store.get(sids[-1]) is not None


# --- /metrics -----------------------------------------------------------------------------------

async def test_metrics_requires_bearer_and_respects_flags(make_env, monkeypatch):
    env = await make_env()
    assert (await env.http.get("/metrics")).status_code == 401
    monkeypatch.setitem(sys.modules, "jellybot.dashboard.metrics", None)
    assert (await env.http.get("/metrics", headers=AUTH)).status_code == 503

    fake = types.ModuleType("jellybot.dashboard.metrics")

    async def render_prometheus(ctx):
        return "jellybot_up 1\n"

    fake.render_prometheus = render_prometheus
    monkeypatch.setitem(sys.modules, "jellybot.dashboard.metrics", fake)
    r = await env.http.get("/metrics", headers=AUTH)
    assert r.status_code == 200 and r.text == "jellybot_up 1\n"
    assert r.headers["cache-control"] == "no-store"

    off = await make_env(metrics_enabled=False)
    assert (await off.http.get("/metrics", headers=AUTH)).status_code == 404
    no_api = await make_env(api_token="")
    assert (await no_api.http.get("/metrics", headers=AUTH)).status_code == 404


# --- onboarding: ordering, core, telegram ---------------------------------------------------------

async def test_view_locks_steps_in_order(make_env):
    env = await make_env()
    view = await onboarding.view(env.ctx)
    statuses = [s["status"] for s in view["steps"]]
    assert [s["id"] for s in view["steps"]] == [
        "core", "telegram", "ai", "hermes", "media", "discord", "subtitles", "dryrun", "golive"]
    assert statuses == ["todo"] + ["locked"] * 8
    assert view["current"] == "core"
    assert view["complete"] is False


async def test_step_behind_locked_step_is_409(make_env):
    env = await make_env()
    with pytest.raises(onboarding.StepError) as e:
        await onboarding.run_test(env.ctx, "telegram")
    assert e.value.status == 409


async def test_unknown_step_is_404_over_http(make_env):
    env = await make_env()
    await login(env)
    r = await env.http.post("/ui/api/onboarding/nope/test", headers={"X-Jellybot-CSRF": await _csrf(env)})
    assert r.status_code == 404


async def _csrf(env: Env) -> str:
    return (await env.http.get("/ui/api/session")).json()["csrf"]


async def test_core_step_passes_with_good_config(make_env):
    env = await make_env()
    view = await onboarding.run_test(env.ctx, "core")
    assert view["status"] == "passed", view
    assert all(c["ok"] for c in view["result"]["checks"])


async def test_core_step_fails_when_dry_run_is_off(make_env):
    env = await make_env(dry_run=False)
    view = await onboarding.run_test(env.ctx, "core")
    assert view["status"] == "failed"
    bad = [c for c in view["result"]["checks"] if not c["ok"]]
    assert [c["name"] for c in bad] == ["dry-run"]
    assert "JELLYBOT_DRY_RUN=true" in bad[0]["hint"]


async def test_telegram_code_flow_verify_then_test(make_env):
    env = await make_env()
    await mark(env, "core")
    started = await onboarding.run_start(env.ctx, "telegram")
    assert started["status"] == "waiting"
    assert "Jellykeeperr onboarding code" in env.telegram.alerts[-1]
    code = re.search(r"code: (\d{6})", env.telegram.alerts[-1]).group(1)
    stored = await env.repo.kv_get("onboarding:telegram:code")
    assert code not in stored  # only a salted hash is stored

    assert await onboarding.verify_telegram_code(env.repo, "000000" if code != "000000" else "111111") == "Wrong code."
    assert (await onboarding.run_test(env.ctx, "telegram"))["status"] == "failed"

    reply = await onboarding.verify_telegram_code(env.repo, code)
    assert reply.startswith("Verified")
    view = await onboarding.run_test(env.ctx, "telegram")
    assert view["status"] == "passed", view


async def test_telegram_code_is_single_use(make_env):
    env = await make_env()
    await mark(env, "core")
    await onboarding.run_start(env.ctx, "telegram")
    code = re.search(r"code: (\d{6})", env.telegram.alerts[-1]).group(1)
    assert (await onboarding.verify_telegram_code(env.repo, code)).startswith("Verified")
    assert "already used" in await onboarding.verify_telegram_code(env.repo, code)


async def test_telegram_code_expires(make_env):
    env = await make_env()
    await mark(env, "core")
    await onboarding.run_start(env.ctx, "telegram")
    code = re.search(r"code: (\d{6})", env.telegram.alerts[-1]).group(1)
    rec = json.loads(await env.repo.kv_get("onboarding:telegram:code"))
    rec["exp"] = time.time() - 1
    await env.repo.kv_set("onboarding:telegram:code", json.dumps(rec))
    assert "expired" in await onboarding.verify_telegram_code(env.repo, code)
    assert await env.repo.kv_get("onboarding:telegram:verified") is None


async def test_telegram_code_locks_out_after_five_wrong_tries(make_env):
    env = await make_env()
    await mark(env, "core")
    await onboarding.run_start(env.ctx, "telegram")
    code = re.search(r"code: (\d{6})", env.telegram.alerts[-1]).group(1)
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        assert await onboarding.verify_telegram_code(env.repo, wrong) == "Wrong code."
    assert "Too many" in await onboarding.verify_telegram_code(env.repo, code)


async def test_telegram_start_without_bot_fails_with_hint(make_env):
    env = await make_env(telegram=None)
    await mark(env, "core")
    res = await onboarding.run_start(env.ctx, "telegram")
    assert res["status"] == "failed"
    assert "JELLYBOT_TELEGRAM_TOKEN" in res["result"]["checks"][0]["hint"]


async def test_telegram_check_exception_becomes_failed_check(make_env):
    class Boom(FakeTGBot):
        async def get_me(self):
            raise RuntimeError("token 123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ012345 rejected")

    env = await make_env(telegram=FakeTelegram(bot=Boom()))
    await mark(env, "core")
    view = await onboarding.run_test(env.ctx, "telegram")
    bot_check = next(c for c in view["result"]["checks"] if c["name"] == "bot token")
    assert bot_check["ok"] is False
    assert "RuntimeError" in bot_check["detail"]
    assert "ABCDEFGH" not in bot_check["detail"]  # redacted


async def test_verify_command_is_owner_only(make_env):
    env = await make_env()
    await mark(env, "core")
    await onboarding.run_start(env.ctx, "telegram")
    code = re.search(r"code: (\d{6})", env.telegram.alerts[-1]).group(1)
    tgbot = TelegramBot(env.core, env.settings, bot=object())
    assert await tgbot.handle_text(f"/verify {code}", 999, 111) is None  # non-owner: no reply
    assert await env.repo.kv_get("onboarding:telegram:verified") is None
    reply = await tgbot.handle_text(f"/verify {code}", 111, 111)
    assert "Verified" in reply
    assert await env.repo.kv_get("onboarding:telegram:verified") is not None
    assert "/verify" in await tgbot.handle_text("/help", 111, 111)
    assert "Usage" in await tgbot.handle_text("/verify", 111, 111)


# --- onboarding: ai, hermes, media, discord, subtitles ----------------------------------------

async def test_ai_step_offline_fails(make_env):
    env = await make_env(health=FakeHealth(Availability.OFFLINE, lm_ok=False))
    await mark(env, "core")
    await mark(env, "telegram")
    view = await onboarding.run_test(env.ctx, "ai")
    assert view["status"] == "failed"
    assert env.health.checks == 1
    lm = next(c for c in view["result"]["checks"] if c["name"] == "LM Studio")
    assert lm["ok"] is False and "JELLYBOT_LMSTUDIO_MODEL_ID" in lm["hint"]


async def test_ai_step_passes_when_online(make_env):
    env = await make_env()
    await mark(env, "core")
    await mark(env, "telegram")
    assert (await onboarding.run_test(env.ctx, "ai"))["status"] == "passed"


async def test_hermes_ping_flow(make_env):
    env = await make_env()
    for step in ("core", "telegram", "ai"):
        await mark(env, step)
    started = await onboarding.run_start(env.ctx, "hermes")
    assert started["status"] == "waiting"
    assert env.hermes.texts == ["Onboarding test: reply 'Jellykeeperr link OK' to the owner."]
    assert (await onboarding.run_test(env.ctx, "hermes"))["status"] == "passed"


async def test_hermes_ping_rejected_fails(make_env):
    env = await make_env(hermes=FakeHermes(accept=False))
    for step in ("core", "telegram", "ai"):
        await mark(env, step)
    res = await onboarding.run_start(env.ctx, "hermes")
    assert res["status"] == "failed"
    assert await env.repo.kv_get("onboarding:hermes:pinged") is None


async def test_media_missing_config_fails_with_env_hint(make_env):
    env = await make_env(clients={"sonarr": FakeService(), "qbittorrent": FakeService(),
                                  "jellyfin": FakeService()})
    for step in ("core", "telegram", "ai", "hermes"):
        await mark(env, step)
    view = await onboarding.run_test(env.ctx, "media")
    assert view["status"] == "failed"
    radarr = next(c for c in view["result"]["checks"] if c["name"] == "Radarr")
    assert radarr["ok"] is False
    assert "JELLYBOT_RADARR_URL" in radarr["hint"]


async def test_media_fails_when_prowlarr_is_down_now_that_it_is_required(make_env):
    clients = {"radarr": FakeService(), "sonarr": FakeService(), "qbittorrent": FakeService(),
               "jellyfin": FakeService(), "prowlarr": FakeService(ok=False, error="unreachable")}
    env = await make_env(clients=clients)
    for step in ("core", "telegram", "ai", "hermes"):
        await mark(env, step)
    view = await onboarding.run_test(env.ctx, "media")
    assert view["status"] == "failed", view
    prowlarr = next(c for c in view["result"]["checks"] if c["name"] == "Prowlarr")
    assert prowlarr["ok"] is False and "JELLYBOT_PROWLARR_URL" in prowlarr["hint"]


async def test_discord_waiting_then_passed_after_marker(make_env):
    discord = FakeDiscord()
    env = await make_env(discord=discord, discord_token="discord-token-0123456789",
                         discord_enabled=True, discord_guild_ids=[42])
    await _mark_until_media(env)
    assert (await onboarding.run_test(env.ctx, "discord"))["status"] == "waiting"  # not started
    assert (await onboarding.run_start(env.ctx, "discord"))["status"] == "waiting"
    view = await onboarding.run_test(env.ctx, "discord")
    assert view["status"] == "waiting"
    assert "/jellystatus" in view["result"]["message"]
    await env.repo.kv_set("discord:last_interaction", str(time.time() + 60))
    assert (await onboarding.run_test(env.ctx, "discord"))["status"] == "passed"


async def test_discord_not_connected_fails(make_env):
    env = await make_env(discord=FakeDiscord(FakeDiscordClient(ready=False)),
                         discord_token="discord-token-0123456789", discord_enabled=True, discord_guild_ids=[42])
    await _mark_until_media(env)
    assert (await onboarding.run_test(env.ctx, "discord"))["status"] == "failed"


async def _mark_until_media(env: Env) -> None:
    for step in ("core", "telegram", "ai", "hermes", "media"):
        await mark(env, step)


async def test_discord_marker_is_written_only_for_authorized_callers(make_env):
    env = await make_env(discord_guild_ids=[42])
    bot = DiscordBot(env.core, env.settings)
    await bot._note_interaction(Caller(user_id=1, user_name="x", guild_id=7, channel_id=1))
    assert await env.repo.kv_get("discord:last_interaction") is None
    await bot._note_interaction(Caller(user_id=1, user_name="x", guild_id=42, channel_id=1))
    assert float(await env.repo.kv_get("discord:last_interaction")) > 0


async def test_discord_marker_never_raises(make_env, monkeypatch):
    env = await make_env(discord_guild_ids=[42])
    bot = DiscordBot(env.core, env.settings)

    async def broken(k, v):
        raise RuntimeError("db gone")

    monkeypatch.setattr(env.repo, "kv_set", broken)
    await bot._note_interaction(Caller(user_id=1, user_name="x", guild_id=42, channel_id=1))  # must not raise


async def test_subtitles_warnings_never_block(make_env, tmp_path):
    clients = {"opensubtitles": FakeService(), "radarr": FakeService(movies=[])}
    env = await make_env(clients=clients, media_root=str(tmp_path))
    for step in ("core", "telegram", "ai", "hermes", "media"):
        await mark(env, step)
    await mark(env, "discord", "skipped")
    view = await onboarding.run_test(env.ctx, "subtitles")
    assert view["status"] == "passed", view
    mount = next(c for c in view["result"]["checks"] if c["name"] == "mount mode")
    assert mount["ok"] is True


async def test_skip_only_for_optional_steps(make_env):
    env = await make_env()
    with pytest.raises(onboarding.StepError) as e:
        await onboarding.skip(env.ctx, "core")
    assert e.value.status == 400
    await mark(env, "core")
    await mark(env, "telegram")
    await mark(env, "ai")
    await mark(env, "hermes")
    await mark(env, "media")
    view = await onboarding.skip(env.ctx, "discord")
    assert view["status"] == "skipped"
    assert (await onboarding.view(env.ctx))["steps"][6]["status"] == "todo"  # subtitles unlocked
    with pytest.raises(onboarding.StepError) as e2:
        await onboarding.run_start(env.ctx, "core")  # core has no interactive start
    assert e2.value.status == 400


async def test_interactive_start_has_cooldown(make_env):
    env = await make_env()
    await mark(env, "core")
    await onboarding.run_start(env.ctx, "telegram")
    with pytest.raises(onboarding.StepError) as e:
        await onboarding.run_start(env.ctx, "telegram")
    assert e.value.status == 429 and "before starting again" in e.value.error
    assert len(env.telegram.alerts) == 1  # the refused start sent nothing
    # After the cooldown (simulated by aging the marker) a new code is sent.
    await env.repo.kv_set("onboarding:telegram:started_at", str(time.time() - onboarding.START_COOLDOWN_S - 1))
    assert (await onboarding.run_start(env.ctx, "telegram"))["status"] == "waiting"
    assert len(env.telegram.alerts) == 2


async def test_ui_root_without_slash_redirects_and_404s_when_disabled(make_env):
    env = await make_env()
    r = await env.http.get("/ui", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "/ui/"
    assert r.headers["cache-control"] == "no-store"
    assert "content-security-policy" in r.headers
    off = await make_env(token="")
    assert (await off.http.get("/ui", follow_redirects=False)).status_code == 404


async def test_bazarr_health_is_one_read_only_get(make_env):
    from jellybot.wiring import _status_check

    class Up:
        def __init__(self):
            self.paths: list[str] = []

        async def get(self, path):
            self.paths.append(path)
            return {}

    class Down(Up):
        async def get(self, path):
            raise httpx.ConnectError("refused")

    up = Up()
    assert await _status_check(up, "/api/system/status")() is True
    assert up.paths == ["/api/system/status"]
    assert await _status_check(Down(), "/api/system/status")() is False


# --- onboarding: dry-run request and go-live -----------------------------------------------------

async def test_dryrun_refuses_when_dry_run_is_off(make_env):
    env = await make_env(dry_run=False)
    await mark_ready_except(env)
    res = await onboarding.run_start(env.ctx, "dryrun")
    assert res["status"] == "failed"
    assert "dry-run is OFF" in res["result"]["message"]
    assert await env.repo.kv_get("onboarding:dryrun:request") is None
    assert await env.repo.list_by_state(db.ACTIVE_STATES) == []


async def mark_ready_except(env: Env) -> None:
    """Every step before `dryrun` passed or skipped."""
    for step in ("core", "telegram", "ai", "hermes", "media"):
        await mark(env, step)
    await mark(env, "discord", "skipped")
    await mark(env, "subtitles", "skipped")


async def test_dryrun_passes_after_request_reaches_failed_dry_run(make_env):
    env = await make_env()
    await mark_ready_except(env)
    started = await onboarding.run_start(env.ctx, "dryrun")
    assert started["status"] == "waiting"
    pid = await env.repo.kv_get("onboarding:dryrun:request")
    req = await env.repo.get_by_public_id(pid)
    assert req.data["source"] == "telegram" and req.data["requester_name"] == "Onboarding test"
    assert req.data["title"] == "Night of the Living Dead" and req.data["year"] == 1968

    waiting = await onboarding.run_test(env.ctx, "dryrun")
    assert waiting["status"] == "waiting"
    assert "Approve the torrent card in Telegram" in waiting["result"]["message"]

    await env.repo.transition(req.id, S.SEARCHING, actor="test")
    await env.repo.transition(req.id, S.AWAITING_APPROVAL, actor="test")
    await env.repo.transition(req.id, S.GRABBING, actor="test")
    await env.repo.transition(req.id, S.FAILED, actor="test", error_code="dry_run")
    view = await onboarding.run_test(env.ctx, "dryrun")
    assert view["status"] == "passed", view


async def test_dryrun_unexpected_terminal_outcome_fails(make_env):
    env = await make_env()
    await mark_ready_except(env)
    await onboarding.run_start(env.ctx, "dryrun")
    req = await env.repo.get_by_public_id(await env.repo.kv_get("onboarding:dryrun:request"))
    await env.repo.transition(req.id, S.CANCELLED, actor="test")
    view = await onboarding.run_test(env.ctx, "dryrun")
    assert view["status"] == "failed"


async def test_golive_passes_when_all_earlier_steps_done(make_env):
    env = await make_env()
    await mark_ready(env)
    view = await onboarding.run_test(env.ctx, "golive")
    assert view["status"] == "passed", view
    dry = next(c for c in view["result"]["checks"] if c["name"] == "Dry-run mode")
    assert dry["ok"] is True and dry["detail"] == "ON"
    assert any("JELLYBOT_DRY_RUN=false" in i for i in view["instructions"])
    assert any("scripts/stack.sh up" in i for i in view["instructions"])
    assert (await onboarding.view(env.ctx))["complete"] is True


async def test_golive_is_locked_while_a_required_step_is_missing(make_env):
    env = await make_env()
    await mark(env, "core")
    await mark(env, "telegram")
    with pytest.raises(onboarding.StepError) as e:
        await onboarding.run_test(env.ctx, "golive")  # 'ai' is not finished
    assert e.value.status == 409
    view = await onboarding.view(env.ctx)
    assert [s["status"] for s in view["steps"]][-1] == "locked"


async def test_reset_clears_all_onboarding_state(make_env):
    env = await make_env()
    await mark_ready(env)
    await mark(env, "golive")
    assert (await onboarding.view(env.ctx))["complete"] is True
    await onboarding.reset(env.ctx)
    view = await onboarding.view(env.ctx)
    assert view["complete"] is False
    assert view["steps"][0]["status"] == "todo"
    assert await env.repo.kv_get("onboarding:core") is None


# --- dashboard endpoint gating ----------------------------------------------------------------------

async def test_dashboard_409_until_onboarding_complete_then_200_or_503(make_env, monkeypatch):
    env = await make_env()
    await login(env)
    r = await env.http.get("/ui/api/dashboard")
    assert r.status_code == 409 and r.json() == {"error": "onboarding incomplete"}

    await mark_ready(env)
    await mark(env, "golive")

    monkeypatch.setitem(sys.modules, "jellybot.dashboard.widgets", None)  # simulate: module not written yet
    r = await env.http.get("/ui/api/dashboard")
    assert r.status_code == 503 and r.json() == {"error": "not available yet"}

    fake = types.ModuleType("jellybot.dashboard.widgets")

    async def collect_widgets(ctx):
        return [Widget(id="mode", title="Mode", kind="stat", data={"value": "DRY RUN", "unit": "", "status": "warn"})]

    fake.collect_widgets = collect_widgets
    monkeypatch.setitem(sys.modules, "jellybot.dashboard.widgets", fake)
    r = await env.http.get("/ui/api/dashboard")
    assert r.status_code == 200
    body = r.json()
    assert body["widgets"][0]["id"] == "mode" and body["generated_at"] > 0


async def test_onboarding_over_http_round_trip(make_env):
    env = await make_env()
    csrf = await login(env)
    h = {"X-Jellybot-CSRF": csrf}
    view = (await env.http.get("/ui/api/onboarding")).json()
    assert view["current"] == "core" and view["complete"] is False
    test = await env.http.post("/ui/api/onboarding/core/test", headers=h)
    assert test.status_code == 200 and test.json()["status"] == "passed"
    assert (await env.http.post("/ui/api/onboarding/telegram/test", headers=h)).status_code == 200
    start = await env.http.post("/ui/api/onboarding/telegram/start", headers=h)
    assert start.status_code == 200 and start.json()["status"] == "waiting"
    assert (await env.http.post("/ui/api/onboarding/discord/skip", headers=h)).status_code == 409
    assert (await env.http.post("/ui/api/onboarding/core/skip", headers=h)).status_code == 400
    assert (await env.http.post("/ui/api/onboarding/hermes/start", headers=h)).status_code == 409
    reset = await env.http.post("/ui/api/onboarding/reset", headers=h)
    assert reset.status_code == 200 and reset.json()["steps"][0]["status"] == "todo"


async def test_wrong_method_on_ui_path_is_404_not_405(make_env):
    env = await make_env()
    r = await env.http.get("/ui/api/login")
    assert r.status_code == 404
    assert r.headers["cache-control"] == "no-store"


def test_build_routes_returns_documented_surface():
    ctx = DashboardContext(core=SimpleNamespace(s=SimpleNamespace(dashboard_token=SecretStr(""),
                                                                  dashboard_session_hours=12),
                                                repo=None, callback_secret=b""),
                           clients={}, health=None, hermes=None, telegram=None, discord=None)
    paths = {getattr(r, "path", None) for r in routes_mod.build_routes(ctx)}
    for expected in ("/ui/", "/ui/static/{name}", "/ui/api/login", "/ui/api/logout", "/ui/api/session",
                     "/ui/api/onboarding", "/ui/api/onboarding/reset", "/ui/api/onboarding/{step_id}/test",
                     "/ui/api/onboarding/{step_id}/start", "/ui/api/onboarding/{step_id}/skip",
                     "/ui/api/dashboard", "/metrics"):
        assert expected in paths, expected


async def test_failed_start_does_not_trigger_cooldown(settings, repo):
    from jellybot.dashboard import onboarding
    from jellybot.dashboard.types import DashboardContext

    class _Core:
        def __init__(self, s, r):
            self.s, self.repo = s, r

    ctx = DashboardContext(core=_Core(settings, repo), clients={}, health=None, hermes=None, telegram=None,
                           discord=None)
    await repo.kv_set("onboarding:core", '{"status": "passed", "checks": [], "message": "", "at": 0}')
    first = await onboarding.run_start(ctx, "telegram")  # no telegram bot -> failed, nothing sent
    assert first["status"] == "failed"
    second = await onboarding.run_start(ctx, "telegram")  # immediately allowed again
    assert second["status"] == "failed"


async def test_ai_and_hermes_steps_are_optional_when_not_configured(make_env):
    env = await make_env(lmstudio_url="", hermes_webhook_url="", hermes_health_url="")
    await mark(env, "core")
    await mark(env, "telegram")
    view = await onboarding.run_test(env.ctx, "ai")
    assert view["status"] == "failed" and "Skip" in view["result"]["message"]
    assert (await onboarding.skip(env.ctx, "ai"))["status"] == "skipped"
