"""Shared domain contracts for Jellykeeperr.

Every module imports its enums and value types from here. Changing a value in
this file is a contract change: update the schema migration, the state machine
and the tests in the same commit.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class MediaType(StrEnum):
    MOVIE = "movie"
    TV = "tv"


class RequestSource(StrEnum):
    DISCORD = "discord"
    TELEGRAM = "telegram"
    HERMES = "hermes"
    SEERR = "seerr"  # optional Seerr front-end (webhook ingest)


class RequestState(StrEnum):
    """Search-first flow (v2.1): nothing is grabbed unless the owner approved one exact release.

    RESOLVING -> SEARCHING -> AWAITING_APPROVAL (one proposed release) -> [owner approves] -> GRABBING -> QUEUED ...
    No qualifying release -> AWAITING_EXCEPTION (near misses) -> [owner approves one] -> GRABBING.
    GRABBING is only reachable from the two approval states; POST /api/v3/release happens only in GRABBING.
    """

    # Pre-approval (read-only work: identity lookup and Prowlarr search)
    RESOLVING = "resolving"  # validate title/year, identity lookup (TMDB/TVDB via *arr lookup, read-only)
    AWAITING_IDENTITY = "awaiting_identity"  # ambiguous match, owner must pick
    SEARCHING = "searching"  # Prowlarr search + policy ranking (read-only)
    AWAITING_APPROVAL = "awaiting_approval"  # one qualifying release proposed to the owner
    AWAITING_EXCEPTION = "awaiting_exception"  # no qualifying release; near misses proposed
    # Post-approval
    GRABBING = "grabbing"  # add to *arr (unmonitored), find the approved release there, grab exactly it
    QUEUED = "queued"  # release grabbed, waiting in client
    DOWNLOADING = "downloading"
    STALLED = "stalled"
    IMPORTING = "importing"
    CHECKING_SUBTITLES = "checking_subtitles"
    # Terminal
    AVAILABLE = "available"
    FAILED = "failed"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


TERMINAL_STATES: frozenset[RequestState] = frozenset(
    {RequestState.AVAILABLE, RequestState.FAILED, RequestState.REJECTED, RequestState.CANCELLED}
)

# States in which the backend is actively waiting on an external system and the
# monitor worker must keep polling regardless of AI availability.
MONITORED_STATES: frozenset[RequestState] = frozenset(
    {
        RequestState.QUEUED,
        RequestState.DOWNLOADING,
        RequestState.STALLED,
        RequestState.IMPORTING,
        RequestState.CHECKING_SUBTITLES,
    }
)


class Availability(StrEnum):
    """Internal availability. Discord only ever sees online/offline."""

    ONLINE = "online"
    BUSY = "busy"  # model loaded but saturated; still accepts requests
    DEGRADED = "degraded"  # AI up, some media service down; requests accepted, flagged
    OFFLINE = "offline"  # Hermes or exact model unavailable -> new requests blocked only if ai_required_for_requests

    @property
    def public(self) -> str:
        return "offline" if self is Availability.OFFLINE else "online"

    @property
    def accepts_new_requests(self) -> bool:
        return self is not Availability.OFFLINE


class ApprovalKind(StrEnum):
    REQUEST = "request"  # approve acquisition of a request
    IDENTITY = "identity"  # pick a candidate identity
    EXCEPTION = "exception"  # accept a release that violates policy
    RETRY = "retry"
    CANCEL = "cancel"  # destructive: cancel an active download
    ALTERNATIVE = "alternative"  # re-search and propose a different release


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"  # proposal materially changed -> invalidated
    EXPIRED = "expired"


class EventCode(StrEnum):
    """Internal Jellykeeperr event codes (not vendor error codes)."""

    MEDIA_AMBIGUOUS = "MEDIA_AMBIGUOUS"
    NO_QUALIFYING_RELEASE = "NO_QUALIFYING_RELEASE"
    DOWNLOAD_STALLED = "DOWNLOAD_STALLED"
    IMPORT_FAILED = "IMPORT_FAILED"
    SUBTITLE_NOT_FOUND = "SUBTITLE_NOT_FOUND"
    SERVICE_UNREACHABLE = "SERVICE_UNREACHABLE"


class Severity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


class EventDelivery(StrEnum):
    QUEUED = "queued"
    DISPATCHED = "dispatched"  # POSTed to Hermes webhook
    ANSWERED = "answered"  # valid structured response received
    FALLBACK_SENT = "fallback_sent"  # Hermes unavailable -> deterministic Telegram alert
    DROPPED = "dropped"  # stale on revalidation
    FAILED = "failed"


def episode_code(season: int, episode: int) -> str:
    """`S01E05`: the label used in cards, status lines and subtitle labels."""
    return f"S{int(season):02d}E{int(episode):02d}"


class Codec(StrEnum):
    HEVC = "hevc"
    H264 = "h264"
    AV1 = "av1"
    OTHER = "other"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ReleaseCandidate:
    """Normalized release as returned by Radarr/Sonarr interactive search.

    `guid` + `indexer_id` is what is sent back to the *arr to grab exactly this
    release. Indexer names are kept for the owner but never shown on Discord.
    """

    guid: str
    indexer_id: int
    title: str
    size_bytes: int
    seeders: int | None
    resolution: int | None  # vertical lines, e.g. 1080
    codec: Codec
    source: str | None  # "webdl" | "bluray" | "webrip" | "cam" | ... lowercase
    languages: tuple[str, ...] = ()
    protocol: str = "torrent"
    indexer: str = ""
    full_season: bool = False
    season_number: int | None = None
    year: int | None = None
    arr_rejections: tuple[str, ...] = ()
    file_extensions: tuple[str, ...] = ()  # when known (rare at search time)
    leechers: int | None = None
    info_url: str = ""
    publish_date: str = ""
    ext_tmdb_id: int | None = None  # ids the indexer reported (Prowlarr), used for the identity check
    ext_imdb_id: str | None = None
    episode_numbers: tuple[int, ...] = ()  # SxxEyy from the title; SxxEyy-Ezz -> (y, z); () = none found


@dataclass(frozen=True, slots=True)
class PolicyViolation:
    rule: str
    detail: str


@dataclass(slots=True)
class RankedCandidate:
    candidate: ReleaseCandidate
    violations: list[PolicyViolation] = field(default_factory=list)
    score: tuple = ()

    @property
    def qualifies(self) -> bool:
        return not self.violations
