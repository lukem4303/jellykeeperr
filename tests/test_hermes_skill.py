"""Hermes skill: stdlib-only CLI, argument validation, token never printed, docs match the contracts."""

from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from jellybot.api.app import create_app
from jellybot.config import Settings
from jellybot.models import EventCode

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "hermes_skill" / "jellybot"
SCRIPT = SKILL / "scripts" / "jellybot.py"
TOKEN = "skill-token-S3CRET-value-42"


def load_cli():
    spec = importlib.util.spec_from_file_location("jellybot_skill_cli", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cli = load_cli()


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("JELLYBOT_API_URL", "http://127.0.0.1:8095/api/v1")
    monkeypatch.setenv("JELLYBOT_API_TOKEN", TOKEN)
    return monkeypatch


def parse(*argv):
    return cli.plan(cli.build_parser().parse_args(list(argv)))


# --- stdlib only, no approval surface -----------------------------------------------------

def test_script_imports_only_the_standard_library():
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules.add(node.module.split(".")[0])
    assert modules <= set(sys.stdlib_module_names), modules - set(sys.stdlib_module_names)


def test_cli_has_no_approve_reject_grab_delete_or_settings_command():
    sub = next(a for a in cli.build_parser()._actions if isinstance(a, argparse._SubParsersAction))
    assert set(sub.choices) == {"health", "list", "status", "diagnostics", "releases", "subtitles", "submit",
                                "propose", "respond"}
    assert not [c for c in sub.choices if any(w in c for w in ("approve", "reject", "grab", "delete", "setting"))]


# --- argument validation ----------------------------------------------------------------------

@pytest.mark.parametrize("argv", [
    ["status", "R1x"], ["status", "42"], ["diagnostics", "R"], ["releases", "R12345678901"],
    ["respond", "E1", "{}"], ["respond", "Ezzzzzzzzzzzz", "{}"],
    ["respond", "E0123456789ab", "[]"], ["respond", "E0123456789ab", "not json"],
    ["respond", "E0123456789ab", json.dumps({"event_id": "E0123456789ff", "summary": "x"})],
    ["respond", "E0123456789ab", json.dumps({"summary": "x" * (17 * 1024)})],
    ["propose", "R1", "retry", "[]"], ["propose", "R1", "retry", "{bad"],
    ["submit", "--type", "movie", "--title", "Nosferatu", "--season", "1"],
    ["submit", "--type", "tv", "--title", "Flash Gordon"],
    ["submit", "--type", "tv", "--title", "Flash Gordon", "--season", "201"],
    ["submit", "--type", "movie", "--title", "   "],
    ["submit", "--type", "movie", "--title", "x" * 201],
    ["submit", "--type", "movie", "--title", "Nosferatu", "--year", "1500"],
    ["submit", "--type", "movie", "--title", "Nosferatu", "--key", "ab"],
    ["submit", "--type", "movie", "--title", "Nosferatu", "--key", "has spaces"],
])
def test_invalid_arguments_are_rejected(argv):
    with pytest.raises((cli.UsageError, SystemExit)):
        parse(*argv)


def test_unknown_propose_kind_is_an_argparse_error():
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["propose", "R1", "approve", "{}"])


def test_valid_plans():
    assert parse("health") == ("GET", "/health", None)
    assert parse("status", "r42") == ("GET", "/requests/R42", None)
    assert parse("releases", "R7") == ("GET", "/requests/R7/releases", None)
    method, path, body = parse("submit", "--type", "movie", "--title", "  The   Nosferatu ", "--year", "1922")
    assert (method, path) == ("POST", "/requests")
    assert body["title"] == "The Nosferatu" and body["year"] == 1922 and body["season"] is None
    assert re.fullmatch(r"[0-9a-f]{24}", body["idempotency_key"])
    _, _, tv = parse("submit", "--type", "tv", "--title", "Flash Gordon", "--season", "2")
    assert tv["season"] == 2 and tv["media_type"] == "tv"
    assert parse("propose", "R1", "exception", '{"release_ref": "0123456789abcdef", "reason": "x"}')[1] == \
        "/requests/R1/proposals"
    _, path, body = parse("respond", "E0123456789ab", json.dumps({"summary": "s"}))
    assert path == "/events/E0123456789ab/response" and body["event_id"] == "E0123456789ab"


# --- configuration ---------------------------------------------------------------------------

def test_config_requires_both_variables(monkeypatch):
    monkeypatch.delenv("JELLYBOT_API_URL", raising=False)
    monkeypatch.delenv("JELLYBOT_API_TOKEN", raising=False)
    with pytest.raises(cli.UsageError):
        cli._config()
    monkeypatch.setenv("JELLYBOT_API_URL", "http://127.0.0.1:8095")
    with pytest.raises(cli.UsageError):
        cli._config()


def test_config_rejects_non_http_and_appends_api_prefix(env):
    env.setenv("JELLYBOT_API_URL", "ftp://127.0.0.1/api/v1")
    with pytest.raises(cli.UsageError):
        cli._config()
    env.setenv("JELLYBOT_API_URL", "http://127.0.0.1:8095/?x=1")
    with pytest.raises(cli.UsageError):
        cli._config()
    env.setenv("JELLYBOT_API_URL", "http://127.0.0.1:8095/")
    assert cli._config() == ("http://127.0.0.1:8095/api/v1", TOKEN)


# --- token never printed --------------------------------------------------------------------

class _FakeResponse:
    status = 200

    def __init__(self, body: bytes):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, n=-1):
        return self._body


class _FakeOpener:
    """Stands in for the HTTP opener; echoes the token back in the response, as a hostile server might."""

    def __init__(self):
        self.seen_auth = None

    def open(self, req, timeout=None):
        self.seen_auth = req.get_header("Authorization")
        return _FakeResponse(json.dumps({"echo": f"token was {TOKEN}"}).encode())


def test_main_sends_bearer_and_never_prints_the_token(env, monkeypatch, capsys):
    opener = _FakeOpener()
    monkeypatch.setattr(cli, "_OPENER", opener)
    assert cli.main(["status", "R1"]) == 0
    out, err = capsys.readouterr()
    assert opener.seen_auth == f"Bearer {TOKEN}"
    assert TOKEN not in out and TOKEN not in err
    assert "[REDACTED]" in out
    assert json.loads(out)["ok"] is True


def test_redaction_helper_masks_token_everywhere(capsys):
    cli._out({"a": f"x {TOKEN} y"}, TOKEN)
    out = capsys.readouterr().out
    assert TOKEN not in out and "[REDACTED]" in out


def test_usage_errors_do_not_print_the_token(env, capsys):
    assert cli.main(["submit", "--type", "tv", "--title", "Flash Gordon"]) == 2
    out, err = capsys.readouterr()
    assert TOKEN not in out and TOKEN not in err


def test_subprocess_unreachable_api_prints_no_token():
    env = {"PATH": os.environ.get("PATH", ""), "JELLYBOT_API_URL": "http://127.0.0.1:9/api/v1",
           "JELLYBOT_API_TOKEN": TOKEN}
    proc = subprocess.run([sys.executable, "-I", str(SCRIPT), "health"], env=env, capture_output=True,
                          text=True, timeout=60, check=False)
    assert proc.returncode == 1
    assert TOKEN not in proc.stdout and TOKEN not in proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False and payload["status"] == 0


def test_subprocess_usage_error_exit_code_and_no_token():
    env = {"PATH": os.environ.get("PATH", ""), "JELLYBOT_API_URL": "http://127.0.0.1:9/api/v1",
           "JELLYBOT_API_TOKEN": TOKEN}
    proc = subprocess.run([sys.executable, "-I", str(SCRIPT), "respond", "E1", "{}"], env=env,
                          capture_output=True, text=True, timeout=60, check=False)
    assert proc.returncode == 2
    assert TOKEN not in proc.stdout and TOKEN not in proc.stderr


# --- documentation matches the contracts ----------------------------------------------------

def test_readme_subscription_lists_every_event_and_owner_chat():
    text = (ROOT / "hermes_skill" / "README.md").read_text(encoding="utf-8")
    line = next(ln for ln in text.splitlines() if "--events" in ln)
    listed = set(re.findall(r"jellybot\.([A-Z_]+)", line))
    assert listed == {e.value for e in EventCode} | {"OWNER_CHAT"}


def test_readme_documents_boot_linger_and_prompt_route():
    text = (ROOT / "hermes_skill" / "README.md").read_text(encoding="utf-8")
    assert "sudo loginctl enable-linger $USER" in text
    assert "--prompt '{prompt}'" in text


def test_api_reference_routes_exist_in_the_app():
    settings = Settings(_env_file=None, api_token="x" * 20)
    app = create_app(type("C", (), {"s": settings, "repo": None})())
    def norm(p: str) -> str:  # parameter names may differ between the docs and the route definitions
        return re.sub(r"\{[a-z_]+\}", "{}", p)

    app_paths = {norm(getattr(r, "path", "")) for r in app.routes}
    text = (SKILL / "references" / "api.md").read_text(encoding="utf-8")
    rows = re.findall(r"^\| (GET|POST) \| `([^`]+)` \|", text, flags=re.MULTILINE)
    assert rows
    for _method, path in rows:
        assert app_paths & {norm(path), norm("/api/v1" + path)}, path
