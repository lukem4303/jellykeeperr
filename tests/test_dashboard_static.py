"""Static checks for the owner dashboard frontend, plus an end-to-end run of the dev preview app.

The preview app (scripts/dashboard_preview.py) is a fake of the /ui API, so these tests prove the
frontend's contract assumptions (login -> session -> onboarding -> test/start -> dashboard) without
the Jellykeeperr services running.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src" / "jellybot" / "dashboard" / "static"
INDEX = STATIC / "index.html"
APP_JS = STATIC / "app.js"
APP_CSS = STATIC / "app.css"
PREVIEW = ROOT / "scripts" / "dashboard_preview.py"
FRONTEND_FILES = (INDEX, APP_JS, APP_CSS)
CSP = "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; frame-ancestors 'none'"
TOKEN = "preview-token-123456"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _load_preview():
    spec = importlib.util.spec_from_file_location("dashboard_preview", PREVIEW)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_frontend_files_exist():
    for path in (INDEX, APP_JS, APP_CSS, PREVIEW):
        assert path.is_file(), f"missing {path}"


def test_index_references_only_own_static_files():
    refs = set(re.findall(r'\b(?:href|src)="([^"]*)"', _text(INDEX)))
    assert refs == {"static/app.css", "static/app.js"}


def test_index_has_no_inline_script_or_style():
    html = _text(INDEX)
    assert not re.search(r"<script(?![^>]*\bsrc=)", html), "inline <script> found"
    assert "<style" not in html


def test_no_inline_style_or_event_handler_attributes():
    for path in FRONTEND_FILES:
        text = _text(path)
        assert "<style" not in text, path
        assert " style=" not in text, f"style attribute in {path.name}"
        assert not re.search(r"\son[a-z]+\s*=", text), f"event-handler attribute in {path.name}"


def test_no_absolute_urls_or_external_resources():
    for path in FRONTEND_FILES:
        text = _text(path)
        assert "http://" not in text, path
        assert "https://" not in text, path


def test_app_js_avoids_html_injection_and_eval():
    js = _text(APP_JS)
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval(", "new Function"):
        assert forbidden not in js, forbidden


def test_app_js_sends_csrf_header_and_credentials():
    js = _text(APP_JS)
    assert "X-Jellybot-CSRF" in js
    assert 'credentials: "same-origin"' in js
    assert 'fetch("api/' in js


def test_app_js_uses_relative_api_urls_only():
    js = _text(APP_JS)
    assert 'fetch("/' not in js
    assert "fetch('/" not in js


@pytest.fixture
def preview():
    return _load_preview()


@pytest.fixture
async def client(preview):
    transport = httpx.ASGITransport(app=preview.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://preview.test") as http:
        yield http


async def test_preview_serves_static_with_csp(client):
    page = await client.get("/ui/")
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]
    assert page.headers["content-security-policy"] == CSP
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["referrer-policy"] == "no-referrer"
    assert page.headers["x-content-type-options"] == "nosniff"
    for name in ("app.js", "app.css"):
        resp = await client.get(f"/ui/static/{name}")
        assert resp.status_code == 200
        assert resp.headers["content-security-policy"] == CSP
    assert (await client.get("/ui/static/secret.py")).status_code == 404
    redirect = await client.get("/ui", follow_redirects=False)
    assert redirect.status_code == 308
    assert redirect.headers["location"] == "/ui/"


async def test_preview_full_flow_login_onboarding_dashboard(client):
    # Signed out: every API call is refused.
    assert (await client.get("/ui/api/session")).status_code == 401
    assert (await client.post("/ui/api/login", json={"token": "wrong-token-value"})).status_code == 401

    login = await client.post("/ui/api/login", json={"token": TOKEN})
    assert login.status_code == 200
    csrf = login.json()["csrf"]
    assert "jb_session" in login.cookies or "jb_session" in client.cookies

    session = (await client.get("/ui/api/session")).json()
    assert session["authenticated"] is True
    assert session["csrf"] == csrf
    assert session["onboarding_complete"] is False
    headers = {"X-Jellybot-CSRF": csrf, "Content-Type": "application/json"}

    # Writes without the CSRF header are refused.
    assert (await client.post("/ui/api/onboarding/core/test", json={})).status_code == 403
    # Dashboard is locked until onboarding completes.
    assert (await client.get("/ui/api/dashboard")).status_code == 409

    steps = (await client.get("/ui/api/onboarding")).json()
    assert steps["complete"] is False
    assert next(s["id"] for s in steps["steps"]) == "core"
    assert len(steps["steps"]) == 9
    assert steps["current"] == "core"

    # Locked steps refuse actions.
    assert (await client.post("/ui/api/onboarding/golive/test", json={}, headers=headers)).status_code == 409

    # Core: fails on the first test, passes on the second.
    first = (await client.post("/ui/api/onboarding/core/test", json={}, headers=headers)).json()
    assert first["status"] == "failed"
    assert any(not c["ok"] and c["hint"] for c in first["result"]["checks"])
    second = (await client.post("/ui/api/onboarding/core/test", json={}, headers=headers)).json()
    assert second["status"] == "passed"

    # Walk the rest: required steps are passed, optional ones are skipped.
    listing = (await client.get("/ui/api/onboarding")).json()
    for step in listing["steps"]:
        if step["id"] == "core" or step["status"] in ("passed", "skipped"):
            continue
        sid = step["id"]
        if not step["required"]:
            skipped = (await client.post(f"/ui/api/onboarding/{sid}/skip", json={}, headers=headers)).json()
            assert skipped["status"] == "skipped"
            continue
        if step["start_label"]:
            started = (await client.post(f"/ui/api/onboarding/{sid}/start", json={}, headers=headers)).json()
            assert started["status"] == "waiting"
            waiting = (await client.post(f"/ui/api/onboarding/{sid}/test", json={}, headers=headers)).json()
            assert waiting["status"] == "waiting"
        else:
            failed = (await client.post(f"/ui/api/onboarding/{sid}/test", json={}, headers=headers)).json()
            assert failed["status"] == "failed"
        passed = (await client.post(f"/ui/api/onboarding/{sid}/test", json={}, headers=headers)).json()
        assert passed["status"] == "passed", sid

    done = (await client.get("/ui/api/onboarding")).json()
    assert done["complete"] is True
    assert done["current"] is None
    assert all(s["status"] in ("passed", "skipped") for s in done["steps"])

    dashboard = (await client.get("/ui/api/dashboard")).json()
    kinds = {w["kind"] for w in dashboard["widgets"]}
    assert kinds == {"stat", "health", "table", "list"}
    assert "generated_at" in dashboard
    assert (await client.get("/ui/api/session")).json()["onboarding_complete"] is True

    # Re-run onboarding clears results and locks the dashboard again.
    reset = await client.post("/ui/api/onboarding/reset", json={}, headers=headers)
    assert reset.status_code == 200
    assert (await client.get("/ui/api/dashboard")).status_code == 409

    # Logout ends the session.
    assert (await client.post("/ui/api/logout", json={}, headers=headers)).status_code == 200
    assert (await client.get("/ui/api/session")).status_code == 401


async def test_preview_start_cooldown_returns_429(client):
    csrf = (await client.post("/ui/api/login", json={"token": TOKEN})).json()["csrf"]
    headers = {"X-Jellybot-CSRF": csrf}
    # Wrong CSRF on a write is 403, not a silent success.
    assert (await client.post("/ui/api/onboarding/core/test", json={}, headers={"X-Jellybot-CSRF": "x"})).status_code == 403
    for _ in range(2):
        await client.post("/ui/api/onboarding/core/test", json={}, headers=headers)
    first = await client.post("/ui/api/onboarding/telegram/start", json={}, headers=headers)
    assert first.status_code == 200
    assert first.json()["status"] == "waiting"
    again = await client.post("/ui/api/onboarding/telegram/start", json={}, headers=headers)
    assert again.status_code == 429
    assert again.json()["error"].startswith("wait ")
    assert again.json()["error"].endswith(" s before starting again")


async def test_preview_rate_limits_failed_logins(preview):
    transport = httpx.ASGITransport(app=preview.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://preview.test") as http:
        for _ in range(10):
            assert (await http.post("/ui/api/login", json={"token": "nope-nope-nope"})).status_code == 401
        limited = await http.post("/ui/api/login", json={"token": TOKEN})
        assert limited.status_code == 429
