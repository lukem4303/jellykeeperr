"""Deterministic release selection. No I/O, no LLM.

Two kinds of failure:
* hard exclusions: never offered, not even as an exception (CAM/telesync, unsafe
  file types, wrong title/year/season, non-torrent where torrents are required);
* soft violations: the candidate is a "near miss" that the owner may accept
  through an explicit exception approval (low seeders, too large, 720p, x265 vs
  policy, single episodes instead of a season pack...).

Requirements are never relaxed silently: `select()` only returns a selection
when a candidate has zero violations.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .config import Settings
from .models import MediaType, PolicyViolation, RankedCandidate, ReleaseCandidate


@dataclass(frozen=True, slots=True)
class Policy:
    media_type: MediaType
    resolution: int = 1080
    codecs: tuple[str, ...] = ("hevc", "h264")
    min_seeders: int = 20
    movie_max_bytes: int = 5 * 1024**3
    tv_max_season_bytes: int = 25 * 1024**3  # a complete season pack must be <= this (inclusive)
    tv_max_episode_bytes: int = 4 * 1024**3  # single-episode request: the release must be <= this (inclusive)
    fallback_resolution: int = 720  # TV only, used when no 1080p pack qualifies; 0 disables
    sources: tuple[str, ...] = ("webdl", "bluray", "webrip")
    blocked_sources: tuple[str, ...] = ("cam", "telesync", "telecine", "workprint", "screener", "ts")
    preferred_language: str = "english"
    require_full_season: bool = True
    blocked_extensions: tuple[str, ...] = (".exe", ".bat", ".cmd", ".scr", ".lnk", ".msi", ".zip", ".rar", ".iso")
    blocked_language_tags: tuple[str, ...] = ()
    expected_year: int | None = None
    expected_season: int | None = None
    # Single-episode mode (TV only, docs/REQUEST_FLOW.md section 8): the release must be exactly this episode of
    # expected_season, as one episode. Season packs and other episodes are hard exclusions.
    expected_episode: int | None = None

    @classmethod
    def from_settings(
        cls, s: Settings, media_type: MediaType, *, year: int | None = None, season: int | None = None,
        episode: int | None = None,
    ) -> Policy:
        return cls(
            media_type=media_type,
            resolution=s.policy_resolution,
            codecs=tuple(s.policy_codecs),
            min_seeders=s.policy_min_seeders,
            movie_max_bytes=s.policy_movie_max_bytes,
            tv_max_season_bytes=s.policy_tv_max_season_bytes,
            tv_max_episode_bytes=s.policy_tv_max_episode_bytes,
            fallback_resolution=s.policy_tv_fallback_resolution,
            sources=tuple(s.policy_sources),
            blocked_sources=tuple(s.policy_blocked_sources),
            preferred_language=s.policy_preferred_language.lower(),
            require_full_season=s.policy_require_full_season,
            blocked_extensions=tuple(s.policy_blocked_extensions),
            blocked_language_tags=tuple(t.lower() for t in s.policy_blocked_language_tags),
            expected_year=year,
            expected_season=season,
            expected_episode=episode if media_type is MediaType.TV else None,
        )

    @property
    def single_episode(self) -> bool:
        return self.media_type is MediaType.TV and self.expected_episode is not None

    def describe(self) -> dict:
        """Serializable summary for events/approval cards."""
        d = {
            "media_type": self.media_type.value,
            "resolution": f"{self.resolution}p",
            "codecs_in_preference_order": list(self.codecs),
            "min_seeders": self.min_seeders,
            "sources": list(self.sources),
            "preferred_language": self.preferred_language,
        }
        if self.media_type is MediaType.MOVIE:
            d["movie_max_bytes_exclusive"] = self.movie_max_bytes
        else:
            d["fallback_resolution"] = f"{self.fallback_resolution}p" if self.fallback_resolution else "none"
            if self.single_episode:
                d["single_episode"] = {"season": self.expected_season, "episode": self.expected_episode,
                                       "tv_max_episode_bytes_inclusive": self.tv_max_episode_bytes}
            else:
                d["require_full_season"] = self.require_full_season
                d["tv_max_season_bytes_inclusive"] = self.tv_max_season_bytes
        return d


@dataclass(slots=True)
class SelectionResult:
    selected: RankedCandidate | None
    qualifying: list[RankedCandidate] = field(default_factory=list)
    near_misses: list[RankedCandidate] = field(default_factory=list)  # soft violations only
    excluded: list[RankedCandidate] = field(default_factory=list)  # hard exclusions
    fallback_used: bool = False  # TV: the selection is a fallback-resolution (720p) pack


# ---------------------------------------------------------------------------

def hard_exclusions(c: ReleaseCandidate, p: Policy) -> list[PolicyViolation]:
    out: list[PolicyViolation] = []
    src = (c.source or "").lower()
    if src in p.blocked_sources:
        out.append(PolicyViolation("blocked_source", f"source '{src}' is never allowed"))
    if p.blocked_language_tags:
        tokens = set(re.split(r"[^a-z0-9]+", (c.title or "").lower()))
        hit = sorted(tokens & set(p.blocked_language_tags))
        if hit:
            out.append(PolicyViolation("foreign_language", f"foreign-language release ({', '.join(hit)})"))
    bad_ext = [e for e in c.file_extensions if e.lower() in p.blocked_extensions]
    if bad_ext:
        out.append(PolicyViolation("unsafe_file_type", f"contains {', '.join(sorted(set(bad_ext)))}"))
    if c.protocol != "torrent":
        out.append(PolicyViolation("protocol", f"protocol '{c.protocol}' not supported"))
    if p.expected_year is not None and c.year is not None and abs(c.year - p.expected_year) > 1:
        out.append(PolicyViolation("year_mismatch", f"release year {c.year} != {p.expected_year}"))
    if p.single_episode:
        out += _single_episode_exclusions(c, p)
    elif (
        p.media_type is MediaType.TV
        and p.expected_season is not None
        and c.season_number is not None
        and c.season_number != p.expected_season
    ):
        out.append(PolicyViolation("season_mismatch", f"season {c.season_number} != {p.expected_season}"))
    # *arr itself flags title/series mismatches in its rejection list.
    for r in c.arr_rejections:
        rl = r.lower()
        if "wrong" in rl and ("movie" in rl or "series" in rl or "season" in rl or "episode" in rl) or "unknown movie" in rl or "unknown series" in rl:
            out.append(PolicyViolation("identity_mismatch", r[:200]))
    return out


def _single_episode_exclusions(c: ReleaseCandidate, p: Policy) -> list[PolicyViolation]:
    """Single-episode request: the release must parse as exactly that season and that one episode."""
    out: list[PolicyViolation] = []
    if c.full_season:
        out.append(PolicyViolation("season_pack", "a complete season pack, not a single episode"))
    if c.season_number != p.expected_season:
        out.append(PolicyViolation("season_mismatch", f"season {c.season_number} != {p.expected_season}"))
    if c.episode_numbers != (p.expected_episode,):
        wanted = f"episode {p.expected_episode}"
        got = ("episode(s) " + ", ".join(map(str, c.episode_numbers))) if c.episode_numbers else "no episode tag"
        out.append(PolicyViolation("episode_mismatch", f"{got}, wanted {wanted}"))
    return out


def soft_violations(c: ReleaseCandidate, p: Policy) -> list[PolicyViolation]:
    out: list[PolicyViolation] = []
    if c.resolution != p.resolution:
        out.append(PolicyViolation("resolution", f"{c.resolution or 'unknown'}p, policy {p.resolution}p"))
    if c.codec.value not in p.codecs:
        out.append(PolicyViolation("codec", f"codec {c.codec.value}, allowed {'/'.join(p.codecs)}"))
    if c.seeders is None:
        out.append(PolicyViolation("seeders", "seeder count unknown"))
    elif c.seeders < p.min_seeders:
        out.append(PolicyViolation("seeders", f"{c.seeders} seeders, minimum {p.min_seeders}"))
    src = (c.source or "").lower()
    if src not in p.sources:
        out.append(PolicyViolation("source", f"source '{src or 'unknown'}', allowed {'/'.join(p.sources)}"))
    if p.media_type is MediaType.MOVIE and not c.size_bytes < p.movie_max_bytes:
        out.append(PolicyViolation("size", f"{c.size_bytes} bytes, must be < {p.movie_max_bytes}"))
    if p.single_episode:
        if c.size_bytes > p.tv_max_episode_bytes:
            out.append(PolicyViolation("size", f"episode {c.size_bytes} bytes, must be <= {p.tv_max_episode_bytes}"))
    elif p.media_type is MediaType.TV:
        if c.size_bytes > p.tv_max_season_bytes:
            out.append(PolicyViolation("size", f"season pack {c.size_bytes} bytes, must be <= {p.tv_max_season_bytes}"))
        if p.require_full_season and not c.full_season:
            out.append(PolicyViolation("season_pack", "not a complete season pack"))
    if c.size_bytes <= 0:
        out.append(PolicyViolation("size", "size unknown"))
    return out


def _codec_rank(c: ReleaseCandidate, p: Policy) -> int:
    try:
        return p.codecs.index(c.codec.value)
    except ValueError:
        return len(p.codecs)


def _lang_rank(c: ReleaseCandidate, p: Policy) -> int:
    if not c.languages:
        return 1  # unknown: neutral
    return 0 if p.preferred_language in (lang.lower() for lang in c.languages) else 2


def _source_rank(c: ReleaseCandidate, p: Policy) -> int:
    try:
        return p.sources.index((c.source or "").lower())
    except ValueError:
        return len(p.sources)


def score(c: ReleaseCandidate, p: Policy) -> tuple:
    """Lower sorts first. Fully deterministic, ties broken by guid."""
    if p.media_type is MediaType.TV:
        # Smallest qualifying complete season pack; codec preference is an
        # explicit, higher-priority ranking rule.
        return (_codec_rank(c, p), c.size_bytes, _lang_rank(c, p), -(c.seeders or 0), c.guid)
    # Movies (owner rule): among releases that pass every rule, the most-seeded one wins; codec preference,
    # English audio and source only break ties.
    return (-(c.seeders or 0), _codec_rank(c, p), _lang_rank(c, p), _source_rank(c, p), c.size_bytes, c.guid)


def _fallback_eligible(c: ReleaseCandidate, soft: list[PolicyViolation], p: Policy) -> bool:
    """TV owner rule: a fallback-resolution pack whose ONLY soft violation is the resolution itself."""
    return (
        p.media_type is MediaType.TV
        and p.fallback_resolution > 0
        and p.fallback_resolution != p.resolution
        and c.resolution == p.fallback_resolution
        and len(soft) == 1
        and soft[0].rule == "resolution"
    )


def rank(candidates: list[ReleaseCandidate], p: Policy) -> SelectionResult:
    qualifying: list[RankedCandidate] = []
    near: list[RankedCandidate] = []
    excluded: list[RankedCandidate] = []
    fallback: list[RankedCandidate] = []
    seen: set[tuple[str, int]] = set()
    for c in candidates:
        key = (c.guid, c.indexer_id)
        if key in seen:
            continue
        seen.add(key)
        hard = hard_exclusions(c, p)
        if hard:
            excluded.append(RankedCandidate(c, hard, score(c, p)))
            continue
        soft = soft_violations(c, p)
        rc = RankedCandidate(c, soft, score(c, p))
        if soft and _fallback_eligible(c, soft, p):
            fallback.append(rc)
        (near if soft else qualifying).append(rc)
    qualifying.sort(key=lambda r: r.score)
    near.sort(key=lambda r: (len(r.violations), r.score))
    fallback_used = False
    if not qualifying and fallback:
        # No qualifying 1080p pack: 720p packs that pass every other rule qualify (owner rule, card says so).
        fallback_used = True
        fb_ids = {id(rc) for rc in fallback}
        qualifying = sorted((RankedCandidate(rc.candidate, [], rc.score) for rc in fallback), key=lambda r: r.score)
        near = [rc for rc in near if id(rc) not in fb_ids]
    return SelectionResult(selected=qualifying[0] if qualifying else None, qualifying=qualifying,
                           near_misses=near, excluded=excluded, fallback_used=fallback_used)


select = rank
