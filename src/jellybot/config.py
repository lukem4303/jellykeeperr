"""Configuration, loaded from environment variables (see .env.example).

Secrets are typed as SecretStr so they never appear in reprs or logs.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Annotated, Any

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

GB = 1024**3

_INLINE_COMMENT = re.compile(r"(^|\s)#.*$")


def _strip_inline_comment(value: object) -> object:
    """`  # REQUIRED numeric` -> "" and `123   # note` -> "123". Values never legitimately contain " #"."""
    if isinstance(value, str):
        return _INLINE_COMMENT.sub("", value).strip()
    return value


class _CommentStrippingSource:
    """Wraps an env/.env settings source: strips inline comments and drops values that end up empty, so the
    field default applies. Docker Compose's env_file passes `KEY=   # comment` through verbatim."""

    def __init__(self, inner: Any):
        self._inner = inner
        self.__name__ = getattr(inner, "__name__", type(inner).__name__)

    def __call__(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in self._inner().items():
            v = _strip_inline_comment(v)
            if v == "":
                continue
            out[k] = v
        return out


IntList = Annotated[list[int], NoDecode]
StrList = Annotated[list[str], NoDecode]


def _csv_ints(v: object) -> object:
    if isinstance(v, str):
        return [int(x) for x in v.replace(" ", "").split(",") if x]
    return v



AI_DEFAULT_URLS = {"openai": "https://api.openai.com/v1", "anthropic": "https://api.anthropic.com",
                   "ollama": "http://localhost:11434"}
AI_PROVIDERS = ("lmstudio", "openai", "anthropic", "ollama")

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="JELLYBOT_", env_file=".env", extra="ignore", env_ignore_empty=True)

    # --- core ---------------------------------------------------------------
    data_dir: str = "/data"
    db_path: str = "/data/jellybot.sqlite3"
    log_level: str = "INFO"
    api_host: str = "0.0.0.0"
    api_port: int = 8095
    api_token: SecretStr = SecretStr("")  # Hermes skill -> private API (scoped)
    public_base_url: str = ""  # optional, for links in Telegram only
    dry_run: bool = True  # no grabs, no subtitle writes, no Seerr writes; owner sees "would ..." messages
    callback_secret: SecretStr = SecretStr("")  # HMAC key for Telegram callbacks; generated+persisted if empty

    # --- Discord ------------------------------------------------------------
    discord_enabled: bool = True
    discord_token: SecretStr = SecretStr("")
    discord_guild_ids: IntList = Field(default_factory=list)
    discord_channel_ids: IntList = Field(default_factory=list)  # empty = any channel in guild
    discord_user_ids: IntList = Field(default_factory=list)  # empty = any member
    discord_role_ids: IntList = Field(default_factory=list)  # empty = no role restriction
    discord_bang_alias: bool = False  # !jellyadd text alias (needs message content intent)
    discord_edit_min_interval_s: float = 10.0
    discord_dm_on_available: bool = False  # also DM the requester when available
    discord_ping_on_available: bool = True  # @mention the requester in the request's channel when available

    # --- Telegram (owner only; a separate bot from Hermes' own bot) -----------
    telegram_token: SecretStr = SecretStr("")
    telegram_owner_user_id: int = 0
    telegram_owner_chat_id: int = 0
    approval_ttl_hours: int = 72

    # --- AI availability ------------------------------------------------------
    # Optional AI layer. Leave lmstudio_url empty to run without LM Studio, and the hermes_* URLs empty to run
    # without Hermes; Jellykeeperr then sends plain Telegram alerts instead of AI explanations.
    lmstudio_url: str = ""
    lmstudio_model_id: str = ""
    lmstudio_api_token: SecretStr = SecretStr("")  # only if LM Studio auth is enabled
    # Generic AI provider (takes precedence over the lmstudio_* settings when ai_provider is set):
    # lmstudio | openai (any OpenAI-compatible API: OpenAI, OpenRouter, Groq, vLLM, LocalAI, llama.cpp ...)
    # | anthropic | ollama. Jellykeeperr only checks that ai_model is available; Hermes does the inference.
    ai_provider: str = ""
    ai_url: str = ""  # blank = the provider's public default (openai/anthropic) or http://localhost:11434 (ollama)
    ai_model: str = ""
    ai_api_key: SecretStr = SecretStr("")
    # Send Telegram alerts when the AI model/provider goes down or comes back (only relevant when
    # ai_required_for_requests is true; otherwise the AI being down changes nothing for requests).
    ai_alerts: bool = False
    hermes_webhook_url: str = ""
    hermes_webhook_secret: SecretStr = SecretStr("")
    hermes_health_url: str = ""
    health_poll_interval_s: int = 30
    require_model_loaded: bool = True  # False = model "available" (downloaded) is enough
    # False (default) = requests are accepted whether or not Hermes/LM Studio are up: every decision is a
    # deterministic Telegram card, and problems become plain alerts while the AI is down.
    # True = refuse new requests while the AI layer is offline.
    ai_required_for_requests: bool = False

    # --- media services -------------------------------------------------------
    radarr_url: str = ""
    radarr_api_key: SecretStr = SecretStr("")
    radarr_quality_profile_id: int = 0  # 0 = first profile
    radarr_root_folder: str = ""  # empty = first root folder
    sonarr_url: str = ""
    sonarr_api_key: SecretStr = SecretStr("")
    sonarr_quality_profile_id: int = 0
    sonarr_root_folder: str = ""
    sonarr_language_profile_id: int = 0  # Sonarr v3 only
    prowlarr_url: str = ""
    prowlarr_api_key: SecretStr = SecretStr("")
    qbit_url: str = ""
    qbit_username: str = ""
    qbit_password: SecretStr = SecretStr("")
    jellyfin_url: str = ""
    jellyfin_api_key: SecretStr = SecretStr("")
    bazarr_url: str = ""
    bazarr_api_key: SecretStr = SecretStr("")
    opensubtitles_api_key: SecretStr = SecretStr("")
    opensubtitles_username: str = ""
    opensubtitles_password: SecretStr = SecretStr("")
    opensubtitles_user_agent: str = "Jellybot v0.1"

    # --- VPN protection (qBittorrent tunnel state; no gluetun API) -----------------------
    vpn_check_enabled: bool = True  # needs qbit_url; reads qBittorrent's connection status + external IP
    vpn_required: bool = True  # with the check configured: refuse new grabs unless the VPN check passes
    vpn_home_ip_url: str = "https://api.ipify.org?format=json"  # this host's own (non-VPN) public IP; empty = unknown


    # --- optional Seerr integration -----------------------------------------
    seerr_enabled: bool = False
    seerr_url: str = ""
    seerr_api_key: SecretStr = SecretStr("")
    seerr_webhook_secret: SecretStr = SecretStr("")  # shared Authorization header value

    # --- release policy -----------------------------------------------------
    policy_resolution: int = 1080
    policy_codecs: StrList = Field(default_factory=lambda: ["hevc", "h264"])  # preference order
    policy_min_seeders: int = 20
    policy_movie_max_bytes: int = 5 * GB  # strictly less than
    policy_tv_max_season_bytes: int = 25 * GB  # a complete season pack must be <= this
    policy_tv_max_episode_bytes: int = 4 * GB  # single-episode request: the release must be <= this (4 GiB)
    policy_tv_fallback_resolution: int = 720  # used only when no 1080p pack qualifies; 0 disables
    policy_sources: StrList = Field(default_factory=lambda: ["webdl", "bluray", "webrip"])
    policy_blocked_sources: StrList = Field(
        default_factory=lambda: ["cam", "telesync", "telecine", "workprint", "screener", "ts"]
    )
    policy_preferred_language: str = "english"
    policy_require_full_season: bool = True
    policy_blocked_language_tags: StrList = Field(default_factory=lambda: [
        "subfrench", "vostfr", "french", "truefrench", "vff", "vfq", "vfi", "german", "ita", "italian", "spanish",
        "latino", "castellano", "rus", "russian", "hindi", "tamil", "telugu", "korsub", "hcsubs", "chs", "cht",
    ])
    policy_blocked_extensions: StrList = Field(
        default_factory=lambda: [".exe", ".bat", ".cmd", ".scr", ".lnk", ".msi", ".zip", ".rar", ".iso", ".js", ".vbs"]
    )

    # --- subtitles ------------------------------------------------------------
    subtitle_language: str = "en"
    subtitle_provider: str = "opensubtitles"  # opensubtitles (strict SRT path) | none
    bazarr_status_enabled: bool = True  # read-only status checks via Bazarr
    bazarr_scan_after_write: bool = False  # PATCH scan-disk after writing an SRT
    subtitle_max_bytes: int = 2 * 1024 * 1024
    # Media path mapping: *arr-reported path prefix -> path inside this container.
    # e.g. "/data/media=/media" ; several separated by ';'. Writes only allowed under media_root.
    media_path_map: str = ""
    media_root: str = "/media"
    tmdb_api_key: SecretStr = SecretStr("")  # optional, posters/autocomplete enrichment only

    # --- owner dashboard (/ui) --------------------------------------------------
    dashboard_token: SecretStr = SecretStr("")  # >= 16 chars; empty disables /ui
    dashboard_session_hours: int = 12
    metrics_enabled: bool = True  # /metrics (Prometheus, bearer api_token)

    # --- worker timings -------------------------------------------------------
    monitor_interval_s: int = 30
    stall_timeout_s: int = 3600
    import_timeout_s: int = 3 * 3600
    max_retries: int = 3
    http_timeout_s: float = 15.0
    user_active_request_limit: int = 5  # per-Discord-user quota (Seerr-style)
    event_cooldown_s: int = 1800
    # A service must stay unreachable this long before the owner is told; everything that is down at that moment
    # is reported in one alert (a stack restart = one message, not one per service).
    outage_grace_s: int = 180

    @classmethod
    def settings_customise_sources(cls, settings_cls: Any, init_settings: Any, env_settings: Any,
                                   dotenv_settings: Any, file_secret_settings: Any) -> tuple[Any, ...]:
        return (init_settings, _CommentStrippingSource(env_settings), _CommentStrippingSource(dotenv_settings),
                file_secret_settings)

    @field_validator("discord_guild_ids", "discord_channel_ids", "discord_user_ids", "discord_role_ids", mode="before")
    @classmethod
    def _split_ints(cls, v: object) -> object:
        return _csv_ints(v)

    @property
    def ai_kind(self) -> str:
        """Effective AI provider: the explicit ai_provider, else "lmstudio" when the legacy lmstudio_url is set."""
        kind = self.ai_provider.strip().lower()
        if kind in ("", "none", "off"):
            return "lmstudio" if self.lmstudio_url.strip() and kind == "" else ""
        return kind

    @property
    def ai_base_url(self) -> str:
        if self.ai_provider.strip():
            url = self.ai_url.strip() or AI_DEFAULT_URLS.get(self.ai_kind, "")
        else:
            url = self.lmstudio_url.strip()
        return url.rstrip("/")

    @property
    def ai_model_id(self) -> str:
        return (self.ai_model if self.ai_provider.strip() else self.lmstudio_model_id).strip()

    @property
    def ai_secret(self) -> str:
        key = self.ai_api_key if self.ai_provider.strip() else self.lmstudio_api_token
        return key.get_secret_value()

    @property
    def lmstudio_enabled(self) -> bool:
        """True when an AI model check is configured (any provider; the name is kept for compatibility)."""
        return bool(self.ai_kind and self.ai_base_url and self.ai_model_id)

    @property
    def hermes_enabled(self) -> bool:
        return bool(self.hermes_webhook_url.strip())

    @field_validator("policy_codecs", "policy_sources", "policy_blocked_sources", "policy_blocked_extensions",
                     "policy_blocked_language_tags", mode="before")
    @classmethod
    def _split_str(cls, v: object) -> object:
        if isinstance(v, str):
            return [x.strip().lower() for x in v.split(",") if x.strip()]
        return v


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
