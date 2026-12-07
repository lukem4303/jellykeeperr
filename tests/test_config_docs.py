"""Every setting must be documented in .env.example, and the example must parse."""
from __future__ import annotations

import pathlib

from jellybot.config import Settings

ROOT = pathlib.Path(__file__).resolve().parents[1]
INTERNAL = {"data_dir", "db_path", "media_root"}  # set by compose


def _example_keys() -> dict[str, str]:
    out = {}
    for line in (ROOT / ".env.example").read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def test_every_setting_documented():
    keys = _example_keys()
    missing = [f for f in Settings.model_fields if f not in INTERNAL and f"JELLYBOT_{f.upper()}" not in keys]
    assert not missing, missing


def test_example_parses(monkeypatch):
    for k, v in _example_keys().items():
        monkeypatch.setenv(k, v)
    s = Settings(_env_file=None)
    assert s.dry_run is True
    assert s.policy_codecs == ["hevc", "h264"]
    assert s.policy_movie_max_bytes == 5 * 1024**3


def test_inline_comments_from_docker_env_file_are_ignored(monkeypatch):
    """Docker Compose passes `KEY=   # comment` through verbatim; that must not crash startup."""
    monkeypatch.setenv("JELLYBOT_TELEGRAM_OWNER_USER_ID", "# REQUIRED numeric")
    monkeypatch.setenv("JELLYBOT_TELEGRAM_OWNER_CHAT_ID", "12345   # private chat")
    monkeypatch.setenv("JELLYBOT_DISCORD_GUILD_IDS", "# REQUIRED, comma-separated")
    monkeypatch.setenv("JELLYBOT_DISCORD_CHANNEL_IDS", "111,222  # channels")
    monkeypatch.setenv("JELLYBOT_DRY_RUN", "true                 # true = no grabs")
    monkeypatch.setenv("JELLYBOT_DASHBOARD_TOKEN", "abc#def-not-a-comment-1234")
    s = Settings(_env_file=None)
    assert s.telegram_owner_user_id == 0
    assert s.telegram_owner_chat_id == 12345
    assert s.discord_guild_ids == []
    assert s.discord_channel_ids == [111, 222]
    assert s.dry_run is True
    assert s.dashboard_token.get_secret_value() == "abc#def-not-a-comment-1234"
