"""Dev preview of the Jellykeeperr owner dashboard with FAKE data (no Jellykeeperr services needed).

Usage (from the repo root):
    .venv/bin/python scripts/dashboard_preview.py --port 8099
    then open http://127.0.0.1:8099/ui/   token: preview-token-123456

Serves src/jellybot/dashboard/static/ with the same Content-Security-Policy as the real route, and
implements every /ui/api route from docs/DASHBOARD.md with an in-memory fake:
  - non-interactive steps fail on the first test and pass on the second,
  - interactive steps (telegram, hermes, discord, dryrun) need start, then pass after two polls,
  - subtitles and discord are optional (skip allowed), the dashboard unlocks once everything is done.
Options: --flaky makes every 4th dashboard poll return 503 (to try the stale warning).
Dev only: no persistence, no hardening.
"""

from __future__ import annotations

import argparse
import hmac
import secrets
import time
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.datastructures import MutableHeaders
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

PREVIEW_TOKEN = "preview-token-123456"
SESSION_COOKIE = "jb_session"
CSRF_HEADER = "x-jellybot-csrf"
START_COOLDOWN_S = 30  # a second "start" on the same step within this window gets 429
STATIC_DIR = Path(__file__).resolve().parents[1] / "src" / "jellybot" / "dashboard" / "static"
STATIC_TYPES = {"app.js": "text/javascript; charset=utf-8", "app.css": "text/css; charset=utf-8"}
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

# Fake onboarding definitions. ok = checks that pass; fail = the check that fails on the first attempt.
STEP_DEFS: list[dict[str, Any]] = [
    {
        "id": "core", "title": "Core", "required": True, "interactive": False, "start_label": "",
        "description": "Database, secrets and configuration.",
        "instructions": ["Check the Jellykeeperr logs if a check fails.", "Fix the value, then run the test again."],
        "ok": [("Database round-trip", "kv write and read in 4 ms"), ("Callback secret", "present")],
        "fail": ("API token", "JELLYBOT_API_TOKEN is empty", "Set JELLYBOT_API_TOKEN in ~/stacks/jellybot/.env, then restart."),
    },
    {
        "id": "telegram", "title": "Telegram", "required": True, "interactive": True,
        "start_label": "Send verification code",
        "description": "Proves the bot reaches you and that you own the owner account.",
        "instructions": ["Press Send verification code.", "Open the Jellykeeperr chat in Telegram.", "Send /verify and the 6-digit code."],
        "ok": [("Bot token", "getMe ok")],
        "fail": ("Owner chat", "TELEGRAM_OWNER_CHAT_ID is not set", "Set it in ~/stacks/jellybot/.env and restart."),
        "start_msg": "Code sent to the owner chat. Reply there with /verify and the code.",
    },
    {
        "id": "ai", "title": "AI model", "required": True, "interactive": False, "start_label": "",
        "description": "LM Studio and the Hermes health endpoint.",
        "instructions": ["Load the model in LM Studio if it is not loaded.", "Run the test again."],
        "ok": [("LM Studio", "reachable"), ("Hermes /health", "ok")],
        "fail": ("Model loaded", "configured model is not loaded", "Load the model in LM Studio, then run the test again."),
    },
    {
        "id": "hermes", "title": "Hermes", "required": True, "interactive": True, "start_label": "Send test ping",
        "description": "A signed test event must reach Hermes and be accepted.",
        "instructions": ["Press Send test ping.", "Check the owner chat for the reply 'Jellykeeperr link OK'."],
        "ok": [("Webhook signature", "accepted")],
        "fail": ("Webhook", "no ping sent yet", "Press Send test ping first."),
        "start_msg": "Ping sent. Wait for the reply in the owner chat.",
    },
    {
        "id": "media", "title": "Media services", "required": True, "interactive": False, "start_label": "",
        "description": "Radarr, Sonarr, qBittorrent and Jellyfin.",
        "instructions": ["Open the failing service in its web UI.", "Run the test again."],
        "ok": [("Radarr", "quality profile found"), ("Sonarr", "healthy"), ("Jellyfin", "public info ok")],
        "fail": ("Radarr root folder", "/media/movies not found", "Check the root folder path matches the mounted volume."),
    },
    {
        "id": "discord", "title": "Discord", "required": False, "interactive": True, "start_label": "Mark start time",
        "description": "Optional. Bot connection and one authorized slash command.",
        "instructions": ["Press Mark start time.", "Type /jellystatus in an allowed Discord server."],
        "ok": [("Bot connected", "guild allowlist visible")],
        "fail": ("/jellystatus", "not seen since the step started", "Press Mark start time, then type /jellystatus."),
        "start_msg": "Start time marked. Type /jellystatus in your Discord server.",
    },
    {
        "id": "subtitles", "title": "Subtitles", "required": False, "interactive": False, "start_label": "",
        "description": "Optional. OpenSubtitles login, quota and the media mount.",
        "instructions": ["Check the OpenSubtitles credentials if the login fails."],
        "ok": [("OpenSubtitles", "login ok, quota 18/20"), ("Media mount", "read-only, mounted")],
        "fail": ("Movie path", "Radarr path maps to no file", "Check the media volume in the compose file."),
    },
    {
        "id": "dryrun", "title": "Dry-run test", "required": True, "interactive": True,
        "start_label": "Create test request",
        "description": "A test request goes through the normal Telegram approval card.",
        "instructions": ["Press Create test request.", "Approve or reject the card in Telegram."],
        "ok": [("Approval card", "sent to Telegram")],
        "fail": ("Test request", "not created yet", "Press Create test request first."),
        "start_msg": "Test request created. Answer the approval card in Telegram.",
    },
    {
        "id": "golive", "title": "Go live", "required": True, "interactive": False, "start_label": "",
        "description": "Summary. Going live means editing .env and restarting the stack yourself.",
        "instructions": ["Edit JELLYBOT_DRY_RUN in .env only when you are ready.", "Then restart the stack."],
        "ok": [("Required steps", "all passed"), ("Dry run", "still ON (informational)")],
        "fail": ("Required steps", "earlier steps not finished", "Finish the steps above."),
    },
]

_sessions: dict[str, dict[str, str]] = {}
_failures: list[float] = []
_flaky = {"enabled": False, "calls": 0}
_steps: list[dict[str, Any]] = []


def _reset_steps() -> None:
    _steps[:] = [
        {
            **definition,
            "skipped": False,
            "result": None,
            "attempts": 0,
            "started": False,
            "polls": 0,
            "last_start": 0.0,
        }
        for definition in STEP_DEFS
    ]


def _check(name: str, detail: str, ok: bool = True, hint: str = "") -> dict[str, Any]:
    return {"name": name, "ok": ok, "detail": detail, "hint": hint}


def _result(status: str, checks: list[dict[str, Any]], message: str) -> dict[str, Any]:
    return {"status": status, "checks": checks, "message": message, "at": time.time()}


def _done(step: dict[str, Any]) -> bool:
    return bool(step["skipped"]) or (step["result"] is not None and step["result"]["status"] == "passed")


def _locked(index: int) -> bool:
    return any(not _done(_steps[j]) for j in range(index))


def _status(index: int) -> str:
    step = _steps[index]
    if _locked(index):
        return "locked"
    if step["skipped"]:
        return "skipped"
    if step["result"] is None:
        return "todo"
    return str(step["result"]["status"])


def _view(index: int) -> dict[str, Any]:
    step = _steps[index]
    return {
        "id": step["id"],
        "title": step["title"],
        "description": step["description"],
        "instructions": list(step["instructions"]),
        "required": step["required"],
        "status": _status(index),
        "start_label": step["start_label"],
        "result": step["result"],
    }


def _complete() -> bool:
    return all(_done(step) for step in _steps)


def _ok_checks(step: dict[str, Any]) -> list[dict[str, Any]]:
    return [_check(name, detail) for name, detail in step["ok"]]


def _run_test(step: dict[str, Any]) -> dict[str, Any]:
    if step["result"] is not None and step["result"]["status"] == "passed":
        return step["result"]
    if step["interactive"]:
        if not step["started"]:
            name, detail, hint = step["fail"]
            return _result("failed", [_check(name, detail, False, hint)], "Press the button first.")
        step["polls"] += 1
        if step["polls"] < 2:
            return _result("waiting", [_check("Waiting for you", "checks again automatically")], "Waiting for you.")
        return _result("passed", _ok_checks(step), "Verified.")
    step["attempts"] += 1
    if step["attempts"] == 1:
        name, detail, hint = step["fail"]
        checks = _ok_checks(step) + [_check(name, detail, False, hint)]
        return _result("failed", checks, "1 check failed. Fix it and run the test again.")
    return _result("passed", _ok_checks(step), "All checks passed.")


def _session(request: Request) -> dict[str, str] | None:
    sid = request.cookies.get(SESSION_COOKIE)
    return _sessions.get(sid) if sid else None


def _guard(request: Request, write: bool) -> tuple[dict[str, str] | None, Response | None]:
    sess = _session(request)
    if sess is None:
        return None, JSONResponse({"error": "not signed in"}, status_code=401)
    supplied = request.headers.get(CSRF_HEADER, "")
    if write and not hmac.compare_digest(supplied.encode(), sess["csrf"].encode()):
        return None, JSONResponse({"error": "csrf check failed"}, status_code=403)
    return sess, None


async def _json_body(request: Request) -> Any:
    try:
        return await request.json()
    except ValueError:
        return None


async def index(request: Request) -> Response:
    return FileResponse(STATIC_DIR / "index.html", media_type="text/html; charset=utf-8")


async def ui_redirect(request: Request) -> Response:
    return RedirectResponse("/ui/", status_code=308)


async def static_file(request: Request) -> Response:
    name = request.path_params["name"]
    if name not in STATIC_TYPES:
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(STATIC_DIR / name, media_type=STATIC_TYPES[name])


async def login(request: Request) -> Response:
    now = time.time()
    _failures[:] = [t for t in _failures if now - t < 60]
    if len(_failures) >= 10:
        return JSONResponse({"error": "too many attempts"}, status_code=429, headers={"Retry-After": "60"})
    body = await _json_body(request)
    token = body.get("token") if isinstance(body, dict) else None
    if not isinstance(token, str) or not hmac.compare_digest(token.encode(), PREVIEW_TOKEN.encode()):
        _failures.append(now)
        return JSONResponse({"error": "invalid token"}, status_code=401)
    _failures.clear()
    sid = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(32)
    _sessions[sid] = {"csrf": csrf}
    response = JSONResponse({"csrf": csrf})
    response.set_cookie(SESSION_COOKIE, sid, httponly=True, samesite="strict", path="/ui")
    return response


async def logout(request: Request) -> Response:
    sess, error = _guard(request, write=True)
    if error is not None:
        return error
    for sid, value in list(_sessions.items()):
        if value is sess:
            del _sessions[sid]
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE, path="/ui")
    return response


async def session(request: Request) -> Response:
    sess, error = _guard(request, write=False)
    if error is not None:
        return error
    return JSONResponse(
        {
            "authenticated": True,
            "csrf": sess["csrf"],
            "onboarding_complete": _complete(),
            "dry_run": True,
            "version": "preview",
        }
    )


def _onboarding_payload() -> dict[str, Any]:
    views = [_view(i) for i in range(len(_steps))]
    current = next((v["id"] for v in views if v["status"] not in ("passed", "skipped")), None)
    return {"complete": _complete(), "current": current, "steps": views}


async def onboarding(request: Request) -> Response:
    _, error = _guard(request, write=False)
    if error is not None:
        return error
    return JSONResponse(_onboarding_payload())


async def onboarding_reset(request: Request) -> Response:
    _, error = _guard(request, write=True)
    if error is not None:
        return error
    _reset_steps()
    return JSONResponse(_onboarding_payload())


async def onboarding_step(request: Request) -> Response:
    _, error = _guard(request, write=True)
    if error is not None:
        return error
    step_id = request.path_params["step_id"]
    action = request.path_params["action"]
    index_of = next((i for i, s in enumerate(_steps) if s["id"] == step_id), None)
    if index_of is None:
        return JSONResponse({"error": "unknown step"}, status_code=404)
    if action not in ("test", "start", "skip"):
        return JSONResponse({"error": "unknown action"}, status_code=404)
    if _locked(index_of):
        return JSONResponse({"error": "finish the earlier steps first"}, status_code=409)
    step = _steps[index_of]
    if action == "start":
        if not step["interactive"]:
            return JSONResponse({"error": "this step has no start action"}, status_code=400)
        wait = START_COOLDOWN_S - (time.time() - step["last_start"])
        if wait > 0:
            return JSONResponse(
                {"error": f"wait {int(wait) + 1} s before starting again"}, status_code=429, headers={"Retry-After": str(int(wait) + 1)}
            )
        step["last_start"] = time.time()
        step["started"] = True
        step["polls"] = 0
        step["result"] = _result("waiting", [_check("Started", "waiting for you")], step["start_msg"])
    elif action == "skip":
        if step["required"]:
            return JSONResponse({"error": "required steps cannot be skipped"}, status_code=400)
        step["skipped"] = True
    else:
        step["result"] = _run_test(step)
    return JSONResponse(_view(index_of))


async def dashboard(request: Request) -> Response:
    _, error = _guard(request, write=False)
    if error is not None:
        return error
    _flaky["calls"] += 1
    if _flaky["enabled"] and _flaky["calls"] % 4 == 0:
        return JSONResponse({"error": "temporarily unavailable"}, status_code=503)
    if not _complete():
        return JSONResponse({"error": "onboarding incomplete"}, status_code=409)
    return JSONResponse({"generated_at": time.time(), "widgets": _widgets()})


def _widgets() -> list[dict[str, Any]]:
    return [
        {"id": "availability", "title": "Availability", "kind": "stat", "size": "s", "order": 10,
         "data": {"value": "online", "unit": "", "trend": "since 10:12", "status": "ok"}},
        {"id": "mode", "title": "Mode", "kind": "stat", "size": "s", "order": 20,
         "data": {"value": "DRY RUN", "unit": "", "trend": "no grabs are sent", "status": "warn"}},
        {"id": "active_requests", "title": "Active requests", "kind": "stat", "size": "s", "order": 30,
         "data": {"value": 2, "unit": "requests", "status": "ok"}},
        {"id": "pending_approvals", "title": "Pending approvals", "kind": "stat", "size": "s", "order": 40,
         "data": {"value": 1, "unit": "waiting", "trend": "oldest 4 min", "status": "warn"}},
        {"id": "services", "title": "Services", "kind": "health", "size": "m", "order": 50,
         "data": {"items": [
             {"name": "LM Studio", "status": "ok", "detail": "model loaded"},
             {"name": "Hermes", "status": "ok", "detail": "health ok"},
             {"name": "Radarr", "status": "ok", "detail": "queue 3"},
             {"name": "Sonarr", "status": "warn", "detail": "slow response (2.1 s)"},
             {"name": "Prowlarr", "status": "ok", "detail": "indexers healthy"},
             {"name": "qBittorrent", "status": "idle", "detail": "no torrents"},
             {"name": "Jellyfin", "status": "bad", "detail": "timeout after 5 s"},
             {"name": "Bazarr", "status": "idle", "detail": "not configured"},
         ]}},
        {"id": "requests", "title": "Active requests", "kind": "table", "size": "l", "order": 60,
         "data": {"columns": ["ID", "Title", "State", "Progress", "ETA"],
                  "rows": [[101, "Night of the Living Dead (1968)", "downloading", "54 %", "12 min"],
                           [102, "Charade (1963)", "searching", "-", "-"]],
                  "empty": "No active requests."}},
        {"id": "recent", "title": "Recent", "kind": "list", "size": "m", "order": 70,
         "data": {"items": [
             {"text": "Nosferatu (1922)", "meta": "available, 2 h ago", "status": "ok"},
             {"text": "Charade (1963)", "meta": "failed: no release found", "status": "bad"},
             {"text": "Detour (1945)", "meta": "rejected by owner", "status": "idle"},
         ], "empty": "Nothing finished yet."}},
        {"id": "events", "title": "Events", "kind": "list", "size": "m", "order": 80,
         "data": {"items": [
             {"text": "approval.sent", "meta": "request 102, delivered", "status": "ok"},
             {"text": "notify.retry", "meta": "telegram 429, retrying", "status": "warn"},
         ], "empty": "No events."}},
        {"id": "system", "title": "System", "kind": "table", "size": "m", "order": 90,
         "data": {"columns": ["Metric", "Value"],
                  "rows": [["Uptime", "3d 4h"], ["Process RSS", "212 MB"], ["Memory limit", "2.0 GB"],
                           ["DB size", "18.4 MB"], ["Outbox backlog", 0], ["Version", "preview"]],
                  "empty": "No data."}},
    ]


class SecurityHeaders:
    """Adds the same headers the real route sends to every response."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Any) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers[name] = value
            await send(message)

        await self.app(scope, receive, send_with_headers)


routes = [
    Route("/ui", ui_redirect, methods=["GET"]),
    Route("/ui/", index, methods=["GET"]),
    Route("/ui/static/{name}", static_file, methods=["GET"]),
    Route("/ui/api/login", login, methods=["POST"]),
    Route("/ui/api/logout", logout, methods=["POST"]),
    Route("/ui/api/session", session, methods=["GET"]),
    Route("/ui/api/onboarding", onboarding, methods=["GET"]),
    Route("/ui/api/onboarding/reset", onboarding_reset, methods=["POST"]),
    Route("/ui/api/onboarding/{step_id}/{action}", onboarding_step, methods=["POST"]),
    Route("/ui/api/dashboard", dashboard, methods=["GET"]),
]

app = Starlette(routes=routes, middleware=[Middleware(SecurityHeaders)])
_reset_steps()


def main() -> None:
    parser = argparse.ArgumentParser(description="Jellykeeperr dashboard preview (fake data).")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8099)
    parser.add_argument("--flaky", action="store_true", help="every 4th dashboard poll returns 503")
    args = parser.parse_args()
    _flaky["enabled"] = args.flaky
    print(f"Jellykeeperr dashboard preview: http://{args.host}:{args.port}/ui/  token: {PREVIEW_TOKEN}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
