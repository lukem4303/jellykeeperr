"""Normalization of Radarr/Sonarr payloads into Jellykeeperr value types.

Everything here is pure (no I/O) and defensive: *arr payloads differ between
versions, so every field is optional and malformed values degrade to "unknown"
rather than raising. Unknown values never make a release *more* acceptable:
the policy engine treats unknown seeders/resolution/source as violations.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ..models import Codec, ReleaseCandidate

# --- codec -------------------------------------------------------------------

_HEVC = re.compile(r"(?<![a-z0-9])(x\.?265|h\.?265|hevc)(?![a-z0-9])", re.IGNORECASE)
_H264 = re.compile(r"(?<![a-z0-9])(x\.?264|h\.?264|avc)(?![a-z0-9])", re.IGNORECASE)
_AV1 = re.compile(r"(?<![a-z0-9])av1(?![a-z0-9])", re.IGNORECASE)
_OTHER_CODEC = re.compile(r"(?<![a-z0-9])(xvid|divx|vp9|mpeg-?2|vc-?1)(?![a-z0-9])", re.IGNORECASE)


def parse_codec(text: str) -> Codec:
    if not text:
        return Codec.UNKNOWN
    if _HEVC.search(text):
        return Codec.HEVC
    if _H264.search(text):
        return Codec.H264
    if _AV1.search(text):
        return Codec.AV1
    if _OTHER_CODEC.search(text):
        return Codec.OTHER
    return Codec.UNKNOWN


# --- source --------------------------------------------------------------------

# *arr quality source values (Radarr: QualitySource, Sonarr: QualitySource) -> policy vocabulary.
_SOURCE_MAP = {
    "webdl": "webdl", "web": "webdl", "web-dl": "webdl",
    "webrip": "webrip",
    "bluray": "bluray", "blurayraw": "bluray", "remux": "bluray",
    "cam": "cam", "telesync": "telesync", "telecine": "telecine", "workprint": "workprint",
    "screener": "screener",
    "dvd": "dvd", "tv": "tv", "television": "tv", "televisionraw": "tv",
}

# Title patterns for sources that must be hard-blocked even if *arr mis-parses them.
# Short uppercase tags (TS, TC) are matched case-sensitively as whole tokens.
_BLOCKED_TITLE: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?<![A-Za-z0-9])(HD-?CAM|CAM-?RIP)(?![A-Za-z0-9])", re.IGNORECASE), "cam"),
    (re.compile(r"(?<![A-Za-z0-9])CAM(?![A-Za-z0-9])"), "cam"),  # upper-case only: the film "Cam" exists
    (re.compile(r"(?<![A-Za-z0-9])(TELESYNC|HD-?TS|PDVD)(?![A-Za-z0-9])", re.IGNORECASE), "telesync"),
    (re.compile(r"(?<![A-Za-z0-9])TS(?![A-Za-z0-9])"), "telesync"),
    (re.compile(r"(?<![A-Za-z0-9])(TELECINE|HD-?TC)(?![A-Za-z0-9])", re.IGNORECASE), "telecine"),
    (re.compile(r"(?<![A-Za-z0-9])TC(?![A-Za-z0-9])"), "telecine"),
    (re.compile(r"(?<![A-Za-z0-9])WORKPRINT(?![A-Za-z0-9])", re.IGNORECASE), "workprint"),
    (re.compile(r"(?<![A-Za-z0-9])(DVD-?SCR|BD-?SCR|SCREENER)(?![A-Za-z0-9])", re.IGNORECASE), "screener"),
]

_TITLE_SOURCE: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?<![a-z0-9])web-?rip(?![a-z0-9])", re.IGNORECASE), "webrip"),
    (re.compile(r"(?<![a-z0-9])(web-?dl|web)(?![a-z0-9])", re.IGNORECASE), "webdl"),
    (re.compile(r"(?<![a-z0-9])(blu-?ray|bd-?rip|br-?rip|bdremux|remux)(?![a-z0-9])", re.IGNORECASE), "bluray"),
    (re.compile(r"(?<![a-z0-9])(hdtv|pdtv|sdtv)(?![a-z0-9])", re.IGNORECASE), "tv"),
    (re.compile(r"(?<![a-z0-9])(dvd-?rip|dvd)(?![a-z0-9])", re.IGNORECASE), "dvd"),
]


def blocked_source_from_title(title: str) -> str | None:
    for pat, src in _BLOCKED_TITLE:
        if pat.search(title or ""):
            return src
    return None


def parse_source(arr_source: Any, title: str) -> str | None:
    """Blocked-source tags in the title always win (safety); else *arr's value; else title regex."""
    blocked = blocked_source_from_title(title)
    if blocked:
        return blocked
    if isinstance(arr_source, str):
        key = arr_source.strip().lower().replace("_", "")
        if key in _SOURCE_MAP:
            return _SOURCE_MAP[key]
    for pat, src in _TITLE_SOURCE:
        if pat.search(title or ""):
            return src
    return None


# --- resolution / year -----------------------------------------------------------

_RES = re.compile(r"(?<![0-9])(4320|2160|1080|720|576|540|480|360)[pi](?![a-z0-9])", re.IGNORECASE)
_UHD = re.compile(r"(?<![a-z0-9])(4k|uhd)(?![a-z0-9])", re.IGNORECASE)
_YEAR = re.compile(r"(?<![0-9])((?:19|20)\d{2})(?![0-9])")


def parse_resolution(arr_resolution: Any, title: str) -> int | None:
    try:
        r = int(arr_resolution)
        if r > 0:
            return r
    except (TypeError, ValueError):
        pass
    m = _RES.search(title or "")
    if m:
        return int(m.group(1))
    if _UHD.search(title or ""):
        return 2160
    return None


def parse_year(title: str) -> int | None:
    """Last plausible 4-digit year in the title (handles '1900.The.General.1926')."""
    max_year = datetime.now(UTC).year + 2
    years = [int(y) for y in _YEAR.findall(title or "") if 1900 <= int(y) <= max_year]
    return years[-1] if years else None


_UNSAFE_SUFFIX = re.compile(r"(\.(?:exe|bat|cmd|scr|lnk|msi|zip|rar|iso|js|vbs))\s*$", re.IGNORECASE)


# --- helpers ---------------------------------------------------------------------

def _int(v: Any, default: int | None = None) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _rejections(v: Any) -> tuple[str, ...]:
    out: list[str] = []
    if isinstance(v, list):
        for r in v:
            if isinstance(r, str):
                out.append(r)
            elif isinstance(r, dict):
                reason = r.get("reason") or r.get("message") or r.get("type")
                if reason:
                    out.append(str(reason))
    return tuple(out)


def _custom_format_names(v: Any) -> list[str]:
    if not isinstance(v, list):
        return []
    return [str(cf.get("name")) for cf in v if isinstance(cf, dict) and cf.get("name")]


def normalize_release(d: dict[str, Any]) -> ReleaseCandidate | None:
    """Radarr/Sonarr ReleaseResource -> ReleaseCandidate. None if it cannot be grabbed (no guid/indexer)."""
    if not isinstance(d, dict):
        return None
    guid = d.get("guid")
    indexer_id = _int(d.get("indexerId"))
    if not guid or indexer_id is None:
        return None
    title = str(d.get("title") or "")
    q = d.get("quality")
    quality = q.get("quality") if isinstance(q, dict) else None
    if not isinstance(quality, dict):
        quality = {}
    cf_text = " ".join(_custom_format_names(d.get("customFormats")))
    codec = parse_codec(title)
    if codec is Codec.UNKNOWN:
        codec = parse_codec(cf_text)
    langs = tuple(
        str(lang.get("name")).strip().lower()
        for lang in (d.get("languages") or [])
        if isinstance(lang, dict) and lang.get("name")
    )
    seeders = _int(d.get("seeders"))
    season = _int(d.get("mappedSeasonNumber"))
    if season is None:
        season = _int(d.get("seasonNumber"))
    if season is None:  # no field from the *arr: the title's SxxEyy / Sxx tag
        season = _season_number(title)
    protocol = d.get("protocol")
    if isinstance(protocol, str) and protocol:
        protocol = protocol.lower()
    elif d.get("infoHash") or d.get("magnetUrl"):
        protocol = "torrent"
    else:
        protocol = "unknown"
    m = _UNSAFE_SUFFIX.search(title)
    return ReleaseCandidate(
        guid=str(guid),
        indexer_id=indexer_id,
        title=title,
        size_bytes=_int(d.get("size"), 0) or 0,
        seeders=seeders,
        resolution=parse_resolution(quality.get("resolution"), title),
        codec=codec,
        source=parse_source(quality.get("source"), title),
        languages=langs,
        protocol=protocol,
        indexer=str(d.get("indexer") or ""),
        full_season=bool(d.get("fullSeason")),
        season_number=season,
        year=parse_year(title),
        arr_rejections=_rejections(d.get("rejections")),
        file_extensions=(m.group(1).lower(),) if m else (),
        episode_numbers=parse_episode_numbers(title),
    )


_SEASON_TAG = re.compile(r"(?<![a-z0-9])s(\d{1,2})(?:e\d{1,3})?(?![0-9])|(?<![a-z0-9])season[ ._-]?(\d{1,2})(?![0-9])",
                         re.IGNORECASE)
_EPISODE_TAG = re.compile(r"(?<![a-z0-9])s\d{1,2}[ ._-]?e\d{1,3}(?![a-z0-9])", re.IGNORECASE)


def _season_number(title: str) -> int | None:
    m = _SEASON_TAG.search(title or "")
    if not m:
        return None
    return int(m.group(1) or m.group(2))


def _is_season_pack(title: str) -> bool:
    """A season tag without an episode tag (S03 / Season 3 yes, S03E01 no)."""
    return _season_number(title) is not None and not _EPISODE_TAG.search(title or "")


# SxxEyy, optionally followed by more episodes: SxxEyy-Ezz, SxxEyyEzz, SxxEyy-zz.
_EPISODE_RUN = re.compile(r"(?<![a-z0-9])s\d{1,2}[ ._-]?e(\d{1,3})(?![0-9])((?:-?e?\d{1,3}(?![0-9]))*)", re.IGNORECASE)


def parse_episode_numbers(title: str) -> tuple[int, ...]:
    """Episode numbers of the first SxxEyy tag in a release title.

    'Flash.Gordon.S01E05.1080p' -> (5,); 'Flash.Gordon.S01E05-E06.1080p' -> (5, 6); a season pack or a title without an episode
    tag -> (). Only the listed numbers are returned (a range like E05-E08 gives (5, 8)); policy treats any
    multi-episode release as not a single episode, so the exact list is never needed.
    """
    m = _EPISODE_RUN.search(title or "")
    if not m:
        return ()
    numbers = [int(m.group(1)), *(int(n) for n in re.findall(r"\d{1,3}", m.group(2)))]
    return tuple(dict.fromkeys(numbers))


def normalize_prowlarr(d: dict[str, Any]) -> ReleaseCandidate:
    """Prowlarr /api/v1/search result -> ReleaseCandidate (title parsers; Prowlarr has no quality block).

    Only the title is used for resolution/codec/source/year/season. Languages are not reported by Prowlarr, so
    they stay empty (neutral for ranking). The *arr's own indexer id is looked up later at grab time; `indexer_id`
    here is Prowlarr's id, kept for the owner.
    """
    title = str(d.get("title") or "")
    protocol = str(d.get("protocol") or "").lower() or "unknown"
    m = _UNSAFE_SUFFIX.search(title)
    imdb = d.get("imdbId")
    return ReleaseCandidate(
        guid=str(d.get("guid") or ""),
        indexer_id=_int(d.get("indexerId"), 0) or 0,
        title=title,
        size_bytes=_int(d.get("size"), 0) or 0,
        seeders=_int(d.get("seeders")),
        resolution=parse_resolution(None, title),
        codec=parse_codec(title),
        source=parse_source(None, title),
        languages=(),
        protocol=protocol,
        indexer=str(d.get("indexer") or ""),
        full_season=_is_season_pack(title),
        season_number=_season_number(title),
        year=parse_year(title),
        file_extensions=(m.group(1).lower(),) if m else (),
        leechers=_int(d.get("leechers")),
        info_url=str(d.get("infoUrl") or ""),
        publish_date=str(d.get("publishDate") or ""),
        ext_tmdb_id=_int(d.get("tmdbId")) or None,
        ext_imdb_id=str(imdb) if imdb else None,
        episode_numbers=parse_episode_numbers(title),
    )


def normalize_releases(items: Any) -> list[ReleaseCandidate]:
    if not isinstance(items, list):
        return []
    out = []
    for d in items:
        c = normalize_release(d)
        if c is not None:
            out.append(c)
    return out


# --- queue / history -------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class QueueItem:
    download_id: str  # as reported (upper-case hash for torrents); compare case-insensitively
    title: str
    status: str  # lower-case
    tracked_state: str  # trackedDownloadState, lower-case (importpending, importblocked, ...)
    tracked_status: str
    status_messages: tuple[str, ...] = ()
    error_message: str = ""
    size: int = 0
    sizeleft: int = 0
    timeleft_s: int | None = None
    season_number: int | None = None
    episode_id: int | None = None
    raw: dict = field(default_factory=dict, compare=False, repr=False)

    @property
    def progress(self) -> float | None:
        if self.size > 0:
            return max(0.0, min(1.0, 1 - self.sizeleft / self.size))
        return None


_TIMELEFT = re.compile(r"^(?:(\d+)\.)?(\d+):(\d{2}):(\d{2})")


def parse_timespan(v: Any) -> int | None:
    """.NET TimeSpan string 'd.hh:mm:ss' / 'hh:mm:ss' -> seconds."""
    if not isinstance(v, str):
        return None
    m = _TIMELEFT.match(v.strip())
    if not m:
        return None
    d, h, mi, s = (int(x) if x else 0 for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


def _status_messages(v: Any) -> tuple[str, ...]:
    out: list[str] = []
    if isinstance(v, list):
        for sm in v:
            if not isinstance(sm, dict):
                continue
            title = str(sm.get("title") or "")
            msgs = [str(m) for m in (sm.get("messages") or []) if m]
            if msgs:
                out.extend(f"{title}: {m}" if title else m for m in msgs)
            elif title:
                out.append(title)
    return tuple(out)


def normalize_queue_item(d: dict[str, Any]) -> QueueItem | None:
    if not isinstance(d, dict) or not d.get("downloadId"):
        return None
    episode = d.get("episode") if isinstance(d.get("episode"), dict) else {}
    return QueueItem(
        download_id=str(d["downloadId"]),
        title=str(d.get("title") or ""),
        status=str(d.get("status") or "").lower(),
        tracked_state=str(d.get("trackedDownloadState") or "").lower(),
        tracked_status=str(d.get("trackedDownloadStatus") or "").lower(),
        status_messages=_status_messages(d.get("statusMessages")),
        error_message=str(d.get("errorMessage") or ""),
        size=_int(d.get("size"), 0) or 0,
        sizeleft=_int(d.get("sizeleft"), 0) or 0,
        timeleft_s=parse_timespan(d.get("timeleft")),
        season_number=_int(d.get("seasonNumber"), _int(episode.get("seasonNumber"))),
        episode_id=_int(d.get("episodeId")),
        raw=d,
    )


def normalize_queue(items: Any) -> list[QueueItem]:
    if isinstance(items, dict):  # paged /queue response
        items = items.get("records")
    if not isinstance(items, list):
        return []
    return [q for q in (normalize_queue_item(d) for d in items) if q is not None]


def grabbed_download_id(history: Any, guid: str) -> str | None:
    """Find the downloadId of the `grabbed` history record whose data.guid matches."""
    if isinstance(history, dict):  # paged /history response
        history = history.get("records")
    if not isinstance(history, list):
        return None
    for h in history:
        if not isinstance(h, dict):
            continue
        et = str(h.get("eventType") or "").lower()
        if et and et != "grabbed":
            continue
        data = h.get("data") if isinstance(h.get("data"), dict) else {}
        if str(data.get("guid") or "") == guid and h.get("downloadId"):
            return str(h["downloadId"])
    return None


def parse_utc(v: Any) -> datetime | None:
    if not isinstance(v, str) or not v:
        return None
    try:
        dt = datetime.fromisoformat(v)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
