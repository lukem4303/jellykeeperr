"""Approval binding and Telegram callback authentication.

A Telegram button carries `j1:<action>:<token>:<mac>` (<= 64 bytes, Telegram's
callback_data limit). The MAC binds action+token to a server secret, and the
token is bound in the DB to the exact proposal payload hash. A decision is a
single-use compare-and-set on a PENDING row, so replayed or stale callbacks fail.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass

CALLBACK_PREFIX = "j1"
ACTIONS = frozenset({"ok", "no"})  # approve / reject; the approval kind lives in the DB row


def payload_hash(payload: dict) -> str:
    """Canonical hash of a proposal. Any material change produces a new hash."""
    canon = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canon.encode()).hexdigest()


def _mac(secret: bytes, action: str, token: str) -> str:
    return hmac.new(secret, f"{action}:{token}".encode(), hashlib.sha256).hexdigest()[:20]


def encode_callback(secret: bytes, action: str, token: str) -> str:
    if action not in ACTIONS:
        raise ValueError(action)
    data = f"{CALLBACK_PREFIX}:{action}:{token}:{_mac(secret, action, token)}"
    assert len(data.encode()) <= 64
    return data


@dataclass(frozen=True, slots=True)
class Callback:
    action: str
    token: str


def decode_callback(secret: bytes, data: str) -> Callback | None:
    """Returns None for anything malformed or with a bad MAC."""
    parts = data.split(":")
    if len(parts) != 4 or parts[0] != CALLBACK_PREFIX:
        return None
    _, action, token, mac = parts
    if action not in ACTIONS or not token.isalnum() or len(token) > 32:
        return None
    if not hmac.compare_digest(mac, _mac(secret, action, token)):
        return None
    return Callback(action, token)


def is_owner(user_id: int | None, chat_id: int | None, *, owner_user_id: int, owner_chat_id: int) -> bool:
    """Both the numeric user id AND the private chat id must match. Zero config = deny all."""
    if not owner_user_id or not owner_chat_id:
        return False
    return user_id == owner_user_id and chat_id == owner_chat_id
