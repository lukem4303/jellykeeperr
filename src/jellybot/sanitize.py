"""Redaction and untrusted-text handling.

Everything that came from outside (user text, release names, service errors,
subtitle metadata) passes through here before it reaches Discord, Telegram,
logs or an LLM prompt.
"""

from __future__ import annotations

import ipaddress
import re
import unicodedata
from urllib.parse import urlsplit

_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s'\"<>]+", re.IGNORECASE)
_IP = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b")
# key=value / key: value (separator must contain ':' or '='; bare "token not set" is not a secret)
_KEYLIKE = re.compile(
    r"(?i)(api[_-]?key|apikey|token|password|passwd|secret|x-api-key|sid)"
    r"([\"']?\s*[:=]\s*[\"']?)([^\s\"'&,;]+)"
)
# Authorization headers: redact whatever follows the scheme (Bearer/Basic/MediaBrowser ...).
_AUTH_HEADER = re.compile(r"(?i)(authorization[\"']?\s*[:=]\s*[\"']?)([^\r\n,;]+)")
_AUTH_SCHEME = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}")
_TG_BOT_TOKEN = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b")
_IPV6_CANDIDATE = re.compile(r"\[?([0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7})(?:%\w+)?\]?(?::\d+)?")


def _mask_ipv6(m: re.Match[str]) -> str:
    try:
        ipaddress.IPv6Address(m.group(1))
    except ValueError:
        return m.group(0)  # e.g. a time like 12:30:45
    return "<host>"
_LONG_HEX = re.compile(r"\b[a-f0-9]{32,}\b", re.IGNORECASE)
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_UNIX_PATH = re.compile(r"(?<![\w.])/(?:[\w.\- ]+/)+[\w.\- ]*")
_WIN_PATH = re.compile(r"\b[A-Za-z]:\\[^\s'\"<>]+")

_secrets: set[str] = set()


def register_secret(value: str | None) -> None:
    """Exact-match redaction for configured secrets (min length 6)."""
    if value and len(value) >= 6:
        _secrets.add(value)


def redact(text: str | None, *, keep_paths: bool = False, limit: int = 500) -> str:
    if not text:
        return ""
    s = str(text)
    for sec in _secrets:
        s = s.replace(sec, "[REDACTED]")
    s = _AUTH_HEADER.sub(lambda m: f"{m.group(1)}[REDACTED]", s)
    s = _AUTH_SCHEME.sub(lambda m: f"{m.group(1)} [REDACTED]", s)
    s = _KEYLIKE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", s)
    s = _TG_BOT_TOKEN.sub("[REDACTED]", s)
    s = _URL.sub(lambda m: f"<{urlsplit(m.group(0)).scheme}-url>", s)
    s = _IP.sub("<host>", s)
    s = _IPV6_CANDIDATE.sub(_mask_ipv6, s)
    s = _LONG_HEX.sub("<id>", s)
    if not keep_paths:
        s = _UNIX_PATH.sub("<path>", s)
        s = _WIN_PATH.sub("<path>", s)
    s = _CTRL.sub("", s)
    return s[:limit] + ("…" if len(s) > limit else "")


def clean_user_text(text: str, *, limit: int = 120) -> str:
    """Normalize free text from Discord/Telegram users (titles etc.)."""
    s = unicodedata.normalize("NFKC", text)
    s = _CTRL.sub("", s).replace("\n", " ").strip()
    s = re.sub(r"\s{2,}", " ", s)
    return s[:limit]


_DISCORD_MD = re.compile(r"([\\*_`~|>\[\]()#@])")


def discord_escape(text: str) -> str:
    """Escape markdown & neutralize mentions in untrusted text shown on Discord."""
    s = _DISCORD_MD.sub(r"\\\1", text)
    return s.replace("@everyone", "@\u200beveryone").replace("@here", "@\u200bhere")


def html_escape(text: str) -> str:
    """For Telegram parse_mode=HTML."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def safe_child_path(root: str, candidate: str) -> bool:
    """True if `candidate` resolves inside `root` (path traversal guard)."""
    import os

    r = os.path.realpath(root)
    c = os.path.realpath(candidate)
    return c == r or c.startswith(r + os.sep)
