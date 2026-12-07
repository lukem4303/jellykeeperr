#!/usr/bin/env python3
"""Jellykeeperr skill CLI for Hermes (stdlib only).

Talks to Jellykeeperr's private API using JELLYBOT_API_URL and JELLYBOT_API_TOKEN from the environment.
Prints one line of compact JSON. Never prints the token. Read-only except `submit` (creates a request that
waits for the owner's approval), `propose` (asks the owner via Jellykeeperr's Telegram buttons) and `respond`
(stores the structured answer to an event). There is no approve command: only the owner can approve.

Usage:
  jellybot.py health
  jellybot.py list
  jellybot.py status <request_id>
  jellybot.py diagnostics <request_id>
  jellybot.py releases <request_id>
  jellybot.py subtitles <request_id>
  jellybot.py submit --type movie|tv --title TITLE [--year YYYY] [--season N] [--key KEY]
  jellybot.py propose <request_id> exception|retry|alternative|cancel '<json body>'
  jellybot.py respond <event_id> '<json>'
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT_S = 15
MAX_JSON_ARG = 16 * 1024
MAX_OUTPUT = 20000
REQUEST_ID = re.compile(r"^[Rr][0-9]{1,10}$")
EVENT_ID = re.compile(r"^E[0-9a-f]{8,32}$")
KINDS = ("exception", "retry", "alternative", "cancel")

EXIT_OK, EXIT_HTTP, EXIT_USAGE = 0, 1, 2


class UsageError(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: the Authorization header must not be sent anywhere else."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _out(obj: object, token: str = "") -> None:
    s = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
    if token:
        s = s.replace(token, "[REDACTED]")
    if len(s) > MAX_OUTPUT:
        s = json.dumps({"truncated": True, "partial": s[:MAX_OUTPUT]}, separators=(",", ":"))
    print(s)


def _config() -> tuple[str, str]:
    url = os.environ.get("JELLYBOT_API_URL", "").strip().rstrip("/")
    token = os.environ.get("JELLYBOT_API_TOKEN", "").strip()
    if not url or not token:
        raise UsageError("JELLYBOT_API_URL and JELLYBOT_API_TOKEN must be set")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.query or parts.fragment:
        raise UsageError("JELLYBOT_API_URL must be an http(s) base URL")
    if not parts.path.endswith("/api/v1"):
        url = url + "/api/v1"
    return url, token


def _request_id(v: str) -> str:
    if not REQUEST_ID.match(v):
        raise UsageError("request id must look like R42")
    return v.upper()


def _event_id(v: str) -> str:
    if not EVENT_ID.match(v):
        raise UsageError("event id must look like E1a2b3c4d5e6f")
    return v


def _json_obj(v: str) -> dict:
    if len(v.encode()) > MAX_JSON_ARG:
        raise UsageError("JSON argument too large")
    try:
        obj = json.loads(v)
    except ValueError as e:
        raise UsageError(f"invalid JSON argument: {e.msg}") from None
    if not isinstance(obj, dict):
        raise UsageError("JSON argument must be an object")
    return obj


def call(method: str, path: str, body: dict | None = None) -> tuple[int, object]:
    base, token = _config()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with _OPENER.open(req, timeout=TIMEOUT_S) as resp:
            status, raw = resp.status, resp.read(1_000_000)
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read(100_000) if e.fp else b""
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, "reason", e)
        return 0, {"error": "jellybot api unreachable", "detail": type(reason).__name__}
    try:
        parsed: object = json.loads(raw or b"null")
    except ValueError:
        parsed = {"error": "non-JSON response"}
    return status, parsed


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="jellybot.py", description="Jellykeeperr skill CLI (no approvals).")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("health", help="availability and component health")
    sub.add_parser("list", help="active requests")
    for name in ("status", "diagnostics", "releases", "subtitles"):
        sp = sub.add_parser(name)
        sp.add_argument("request_id")
    sp = sub.add_parser("submit", help="new request (always waits for owner approval)")
    sp.add_argument("--type", required=True, choices=["movie", "tv"])
    sp.add_argument("--title", required=True)
    sp.add_argument("--year", type=int)
    sp.add_argument("--season", type=int)
    sp.add_argument("--key", help="idempotency key (default: derived from the request)")
    sp = sub.add_parser("propose", help="ask the owner to approve an action (owner decides in Telegram)")
    sp.add_argument("request_id")
    sp.add_argument("kind", choices=KINDS)
    sp.add_argument("body", help="JSON object, e.g. '{\"reason\": \"...\"}'")
    sp = sub.add_parser("respond", help="structured answer to a Jellykeeperr event")
    sp.add_argument("event_id")
    sp.add_argument("json")
    return p


def plan(args: argparse.Namespace) -> tuple[str, str, dict | None]:
    """Validate arguments and return (method, path, body). Raises UsageError."""
    c = args.cmd
    if c == "health":
        return "GET", "/health", None
    if c == "list":
        return "GET", "/requests", None
    if c == "status":
        return "GET", f"/requests/{_request_id(args.request_id)}", None
    if c in ("diagnostics", "releases", "subtitles"):
        return "GET", f"/requests/{_request_id(args.request_id)}/{c}", None
    if c == "submit":
        title = " ".join(args.title.split())
        if not title or len(title) > 200:
            raise UsageError("title must be 1-200 characters")
        if args.year is not None and not 1888 <= args.year <= 2100:
            raise UsageError("year out of range")
        if args.type == "tv" and (args.season is None or not 0 <= args.season <= 200):
            raise UsageError("TV requests need --season (0-200)")
        if args.type == "movie" and args.season is not None:
            raise UsageError("--season is only valid for TV")
        key = args.key or hashlib.sha256(
            f"{args.type}|{title.lower()}|{args.year}|{args.season}".encode()).hexdigest()[:24]
        if not re.fullmatch(r"[A-Za-z0-9:_.-]{4,80}", key):
            raise UsageError("--key must be 4-80 chars of [A-Za-z0-9:_.-]")
        body = {"idempotency_key": key, "media_type": args.type, "title": title, "year": args.year,
                "season": args.season}
        return "POST", "/requests", body
    if c == "propose":
        rid = _request_id(args.request_id)
        return "POST", f"/requests/{rid}/proposals", {"kind": args.kind, "body": _json_obj(args.body)}
    if c == "respond":
        eid = _event_id(args.event_id)
        obj = _json_obj(args.json)
        if obj.get("event_id", eid) != eid:
            raise UsageError("event_id in JSON does not match the argument")
        obj["event_id"] = eid
        return "POST", f"/events/{eid}/response", obj
    raise UsageError(f"unknown command {c}")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    token = os.environ.get("JELLYBOT_API_TOKEN", "").strip()
    try:
        method, path, body = plan(args)
        status, result = call(method, path, body)
    except UsageError as e:
        _out({"ok": False, "error": str(e)}, token)
        return EXIT_USAGE
    except Exception as e:  # noqa: BLE001 - never print a traceback (it could echo request details); report the type only
        _out({"ok": False, "error": f"internal error: {type(e).__name__}"}, token)
        return EXIT_HTTP
    ok = 200 <= status < 300
    _out({"ok": ok, "status": status, "result": result}, token)
    return EXIT_OK if ok else EXIT_HTTP


if __name__ == "__main__":
    sys.exit(main())
