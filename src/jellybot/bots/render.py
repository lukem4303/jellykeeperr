"""Pure formatting for the Discord and Telegram bots (no I/O, unit-testable).

Two audiences, two rules:

* Discord (public): only `PUBLIC_LABEL`, title/year/season, progress and ETA.
  Never release names, indexers, URLs, error details or secrets. Every piece
  of untrusted text goes through `sanitize.discord_escape`.
* Telegram (owner only): may show release/indexer names and sanitized error
  details. Every piece of untrusted text goes through `sanitize.html_escape`
  (and free-form diagnostics through `sanitize.redact` first).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

from ..db import RequestRow
from ..indexers import indexer_summary_lines
from ..models import ApprovalKind, episode_code
from ..models import RequestState as S
from ..sanitize import discord_escape, html_escape, redact
from ..state_machine import APPROVAL_STATES, PUBLIC_LABEL

FAILED_PUBLIC = "Failed — the owner has been notified"
# Known terminal error codes with a friendly public line. Anything else keeps FAILED_PUBLIC.
# error_message is never shown publicly.
FAILURE_DETAIL: dict[str, str] = {
    "already_available": "Already available on Jellyfin",
    "not_found": "Couldn't find that title. Check the name and year.",
    "dry_run": "Test mode: approved but not downloaded",
    "indexers_unavailable": "Paused \u2014 search sources are down; the owner has been notified",
}
CANCEL_CONSEQUENCE = "Approving cancels the request and removes any active download from the client."
ALTERNATIVE_CONSEQUENCE = (
    "Approving removes the current download from the client (blocklisted so it is not re-grabbed) "
    "and searches again."
)
ALTERNATIVE_APPROVAL_CONSEQUENCE = "Approving excludes the torrent(s) offered and searches again."
DRY_RUN_SUFFIX = " (dry run: nothing will be removed)"
APPROVAL_POLICY = "Every request is approved by the server owner."
TG_MAX = 4000  # Telegram hard limit is 4096 characters per message

# Embed colour per public state.
_AMBER, _BLUE, _PURPLE, _ORANGE, _GREEN, _RED, _GREY = (
    0xF1C40F, 0x3498DB, 0x9B59B6, 0xE67E22, 0x2ECC71, 0xE74C3C, 0x95A5A6,
)
STATE_COLOUR: dict[S, int] = {
    S.AWAITING_APPROVAL: _AMBER,
    S.AWAITING_IDENTITY: _AMBER,
    S.AWAITING_EXCEPTION: _AMBER,
    S.RESOLVING: _BLUE,
    S.SEARCHING: _BLUE,
    S.GRABBING: _BLUE,
    S.QUEUED: _BLUE,
    S.DOWNLOADING: _PURPLE,
    S.IMPORTING: _PURPLE,
    S.CHECKING_SUBTITLES: _PURPLE,
    S.STALLED: _ORANGE,
    S.AVAILABLE: _GREEN,
    S.FAILED: _RED,
    S.REJECTED: _GREY,
    S.CANCELLED: _GREY,
}


# --- small helpers ----------------------------------------------------------------

def progress_fraction(progress: float | None) -> float | None:
    """Normalize progress to 0..1. Accepts 0..1 (qBittorrent) or 0..100 (percent)."""
    if progress is None:
        return None
    try:
        p = float(progress)
    except (TypeError, ValueError):
        return None
    if math.isnan(p):
        return None
    if p > 1.0:
        p = p / 100.0
    return min(max(p, 0.0), 1.0)


def progress_bar(progress: float | None, width: int = 12) -> str:
    """`▓▓▓▓░░░░░░░░ 33%`; empty string when progress is unknown."""
    p = progress_fraction(progress)
    if p is None:
        return ""
    filled = round(p * width)
    return f"{'▓' * filled}{'░' * (width - filled)} {int(p * 100)}%"


def humanize_eta(seconds: float | None) -> str:
    """`45s`, `12m`, `1h 05m`, `2d 3h`; `unknown` for missing/invalid/infinite (qBit uses 8640000)."""
    if seconds is None:
        return "unknown"
    try:
        s = int(seconds)
    except (TypeError, ValueError):
        return "unknown"
    if s < 0 or s >= 8_640_000:
        return "unknown"
    if s < 60:
        return f"{s}s"
    m, _ = divmod(s, 60)
    if m < 60:
        return f"{m}m"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h {m:02d}m"
    d, h = divmod(h, 24)
    return f"{d}d {h}h"


def human_size(n: float | None) -> str:
    if n is None:
        return "?"
    try:
        v = float(n)
    except (TypeError, ValueError):
        return "?"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(v) < 1024 or unit == "TiB":
            return f"{v:.0f} {unit}" if unit == "B" else f"{v:.1f} {unit}"
        v /= 1024
    return "?"  # pragma: no cover


def media_label(title: str | None, year: int | None, season: int | None, episode: int | None = None) -> str:
    """Raw (unescaped) `Title (2020) S01`, or `Title (1962) S01E05` for a single episode."""
    s = (title or "?").strip()
    if year:
        s += f" ({year})"
    if season is not None and episode is not None:
        s += f" {episode_code(season, episode)}"
    elif season is not None:
        s += f" S{int(season):02d}"
    return s


def req_label(req: RequestRow) -> str:
    """Raw (unescaped) label for a request; prefers the resolved canonical title."""
    return media_label(req.canonical_title or req.title, req.year, req.season, req.data.get("episode"))


def normalize_public_id(text: str | None) -> str | None:
    """`r42`, `R42`, `42`, `#42` -> `R42`; None if it is not a request id."""
    if not text:
        return None
    s = text.strip().lstrip("#").upper()
    if s.isdigit():
        s = "R" + s
    if len(s) < 2 or len(s) > 12 or s[0] != "R" or not s[1:].isdigit():
        return None
    return s


# --- Discord (public) ---------------------------------------------------------------

def public_status_label(state: str | S) -> str:
    st = S(state)
    return FAILED_PUBLIC if st is S.FAILED else PUBLIC_LABEL[st]


def failure_detail(error_code: str | None) -> str | None:
    """Friendly public line for a known terminal error code; None for anything else."""
    return FAILURE_DETAIL.get(str(error_code or "").strip().lower())


def already_in_library(req: RequestRow) -> bool:
    return req.state_enum is S.FAILED and str(req.error_code or "").strip().lower() == "already_available"


def already_in_library_text(req: RequestRow) -> str:
    """The requester-facing answer when the title is already in Jellyfin (not an error)."""
    if req.media_type == "tv" and req.season is not None:
        what = (f"Episode {episode_code(int(req.season), int(req.episode))}" if req.episode is not None
                else f"Season {int(req.season)}")
        return f"{what} is already in Jellyfin (every episode is there), so nothing was downloaded. Enjoy!"
    return "This is already in Jellyfin, so nothing was downloaded. You can watch it now. Enjoy!"


def public_status_line(req: RequestRow) -> str:
    """One line for /jellyrequests (already Discord-escaped)."""
    st = req.state_enum
    if already_in_library(req):
        return " · ".join([f"**{req.public_id}**", discord_escape(req_label(req)), "Already in Jellyfin"])
    parts = [f"**{req.public_id}**", discord_escape(req_label(req)), public_status_label(st)]
    if st is S.FAILED and failure_detail(req.error_code):
        parts.append(failure_detail(req.error_code) or "")
    if st is S.DOWNLOADING:
        bar = progress_bar(req.progress, width=8)
        if bar:
            parts.append(bar)
        parts.append(f"ETA {humanize_eta(req.eta_seconds)}")
    return " · ".join(parts)


def discord_status_embed(req: RequestRow) -> dict[str, Any]:
    """Data for the public status embed. Only public fields are read here."""
    st = req.state_enum
    kind = "TV" if req.media_type == "tv" else "Movie"
    requester = discord_escape(str(req.requester_name or "someone")[:64])
    if already_in_library(req):
        return {
            "title": discord_escape(req_label(req))[:250],
            "description": f"{kind} request by {requester}\n{already_in_library_text(req)}",
            "colour": _GREEN,
            "fields": [("Status", "\u2705 Already in Jellyfin", True)],
            "footer": f"Request {req.public_id}",
        }
    fields: list[tuple[str, str, bool]] = [("Status", public_status_label(st), True)]
    if st is S.FAILED and failure_detail(req.error_code):
        fields.append(("Details", failure_detail(req.error_code) or "", False))
    if st is S.DOWNLOADING:
        bar = progress_bar(req.progress)
        if bar:
            fields.append(("Progress", bar, False))
        fields.append(("ETA", humanize_eta(req.eta_seconds), True))
    desc = f"{kind} request by {requester}"
    if st is S.AWAITING_APPROVAL:
        desc += f"\n{APPROVAL_POLICY}"
    return {
        "title": discord_escape(req_label(req))[:250],
        "description": desc,
        "colour": STATE_COLOUR.get(st, _GREY),
        "fields": fields,
        "footer": f"Request {req.public_id}",  # footers don't render markdown: no untrusted text here
    }


def embed_fingerprint(data: Mapping[str, Any]) -> str:
    """Stable string for 'did the rendered content change?' checks."""
    return repr(sorted(data.items()))


def autocomplete_choices(current: str, results: Iterable[tuple[str, str]] | None, *, limit: int = 25
                         ) -> list[tuple[str, str]]:
    """(label, value) pairs for Discord autocomplete: <= 25 entries, labels/values 1..100 chars, deduped.

    The typed text is always offered first so the command works without a search backend.
    """
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(label: str, value: str) -> None:
        label = " ".join(str(label).split())[:100]
        value = " ".join(str(value).split())[:100]
        if not label or not value or (label, value) in seen or len(out) >= limit:
            return
        seen.add((label, value))
        out.append((label, value))

    typed = " ".join((current or "").split())
    if typed:
        add(typed, typed)
    for label, value in results or ():
        add(label, value)
    return out


def discord_help_text() -> str:
    return (
        "**Jellykeeperr commands**\n"
        "`/jellyadd title year type [season] [episode]` — request a movie, a whole TV season, or one episode\n"
        "  e.g. `/jellyadd title:Nosferatu year:1922 type:movie`\n"
        "  e.g. `/jellyadd title:The Lucy Show year:1962 type:tv season:3`\n"
        "  e.g. `/jellyadd title:Flash Gordon year:1954 type:tv season:s01 episode:5`\n"
        "`/jellyrequests` — your active requests with progress\n"
        "`/jellystatus` — whether Jellykeeperr is online\n"
        "`/jellyreport request_id problem` — report a problem with one of your requests\n"
        "  e.g. `/jellyreport request_id:R42 problem:no audio`\n"
        "`/help` — this message\n\n"
        f"**Approval:** {APPROVAL_POLICY} You will see the status message update as it progresses."
    )


# --- Telegram (owner) -------------------------------------------------------------------

def _h(v: Any) -> str:
    return html_escape("" if v is None else str(v))


def _hr(v: Any, limit: int = 300) -> str:
    """Redact then escape free-form text (errors, Hermes reasons)."""
    return html_escape(redact(None if v is None else str(v), keep_paths=True, limit=limit))


def _cut(html: str, limit: int) -> str:
    """Shorten Telegram HTML to at most `limit` chars without leaving an open tag or a split entity.

    Cuts at the last complete line (every line of our markup is self-balanced); if there is no
    line break, falls back to a character cut that backs off any partial tag or `&entity`.
    """
    if len(html) <= limit:
        return html
    cut = html[: max(limit - 2, 0)]
    nl = cut.rfind("\n")
    if nl > 0:
        cut = cut[:nl]
    else:
        if cut.rfind("<") > cut.rfind(">"):
            cut = cut[: cut.rfind("<")]
        if cut.rfind("&") > cut.rfind(";"):
            cut = cut[: cut.rfind("&")]
    return cut + "\n…"


def _clip(html: str) -> str:
    return _cut(html, TG_MAX)


_KIND_TITLE = {
    ApprovalKind.REQUEST: "New request",
    ApprovalKind.IDENTITY: "Confirm identity",
    ApprovalKind.EXCEPTION: "Policy exception",
    ApprovalKind.CANCEL: "Cancel request",
    ApprovalKind.RETRY: "Retry request",
    ApprovalKind.ALTERNATIVE: "Find alternative release",
}
_KIND_HEADER = {ApprovalKind.REQUEST: "Approve download", ApprovalKind.EXCEPTION: "Policy exception"}
_CODEC_TEXT = {"hevc": "HEVC", "h264": "H.264", "av1": "AV1"}
_SOURCE_TEXT = {"webdl": "WEB-DL", "bluray": "BluRay", "webrip": "WEBRip"}
_GiB = 1024**3


def _release_lines(rel: Mapping[str, Any]) -> list[str]:
    lines = []
    if rel.get("title"):
        lines.append(f"Release: <code>{_h(str(rel['title'])[:200])}</code>")
    meta = []
    if rel.get("indexer"):
        meta.append(f"indexer {_h(rel['indexer'])}")
    size = rel.get("size_bytes", rel.get("size"))
    if size is not None:
        meta.append(human_size(size))
    if "seeders" in rel:
        meta.append(f"seeders {_h(rel['seeders'] if rel['seeders'] is not None else 'unknown')}")
    for k in ("resolution", "codec", "source"):
        if rel.get(k):
            meta.append(_h(f"{rel[k]}p" if k == "resolution" else rel[k]))
    if meta:
        lines.append(" · ".join(meta))
    return lines


def _violation_lines(violations: Any) -> list[str]:
    out = []
    for v in list(violations or [])[:15]:
        if isinstance(v, Mapping):
            out.append(f"• {_h(v.get('rule', '?'))}: {_hr(v.get('detail', ''), 160)}")
        else:
            out.append(f"• {_hr(v, 160)}")
    return out


def _size_text(n: Any) -> str:
    try:
        v = int(n)
    except (TypeError, ValueError):
        return "size unknown"
    return f"{v / _GiB:.2f} GB" if v >= _GiB else f"{v / 1024**2:.0f} MB"


def _age_text(age_hours: Any) -> str:
    try:
        h = float(age_hours)
    except (TypeError, ValueError):
        return ""
    if h < 24:
        return f"{int(h)} hour{'s' if int(h) != 1 else ''} old"
    d = int(h // 24)
    return f"{d} day{'s' if d != 1 else ''} old"


def _release_card_lines(rel: Mapping[str, Any], body: Mapping[str, Any]) -> list[str]:
    """Spec §4 lines: full torrent name, size, seeds/leeches/peers, quality, language, indexer, age."""
    peers = rel.get("peers")
    seeds = rel.get("seeders")
    leech = rel.get("leechers")
    lines = [
        f"Torrent: <code>{_h(str(rel.get('title') or '?')[:300])}</code>",
        (f"Size: {_h(_size_text(rel.get('size_bytes')))} · Seeds {_h('?' if seeds is None else seeds)} · "
         f"Leeches {_h('?' if leech is None else leech)} · Peers {_h('?' if peers is None else peers)}"),
    ]
    quality = []
    res = rel.get("resolution")
    if res:
        res_text = f"{res}p"
        if body.get("resolution_fallback"):
            res_text = f"{res}p (no qualifying 1080p found)"
        quality.append(res_text)
    codec = str(rel.get("codec") or "")
    if codec and codec != "unknown":
        quality.append(_CODEC_TEXT.get(codec, codec))
    src = str(rel.get("source") or "")
    if src:
        quality.append(_SOURCE_TEXT.get(src, src))
    langs = [str(x) for x in (rel.get("languages") or []) if x]
    if langs:
        quality.append(", ".join(lang.title() for lang in langs[:3]))
    if rel.get("indexer"):
        quality.append(f"from {_h(rel['indexer'])}")
    age = _age_text(rel.get("age_hours"))
    if age:
        quality.append(age)
    if quality:
        lines.append(" · ".join(_h(q) for q in quality))
    search = body.get("search")
    if isinstance(search, Mapping) and "results" in search:
        lines.append(
            f"Search: {_h(search.get('results'))} result(s) · {_h(search.get('ignored_indexer', 0))} ignored "
            f"(indexer not used by Radarr/Sonarr) · {_h(search.get('ignored_identity', 0))} ignored "
            "(other title or year)")
        lines.extend(_h(line) for line in indexer_summary_lines(search.get("indexers")))
    return lines


def _policy_line(checks: Any) -> str:
    parts = []
    for c in list(checks or [])[:12]:
        if isinstance(c, Mapping):
            parts.append(f"{'✓' if c.get('ok') else '✗'} {_h(c.get('label', '?'))}")
    return ("Policy: " + " ".join(parts)) if parts else ""


EXISTING_EPISODES_LIMIT = 10


def _existing_episodes_line(info: Any) -> str:
    """R7: a whole-season request whose season Jellyfin already partly has. Empty string when there is nothing to say."""
    if not isinstance(info, Mapping):
        return ""
    present = [n for n in info.get("present") or [] if isinstance(n, int) and not isinstance(n, bool)]
    if not present:
        return ""
    shown = ", ".join(f"E{n:02d}" for n in present[:EXISTING_EPISODES_LIMIT])
    if len(present) > EXISTING_EPISODES_LIMIT:
        shown += ", …"
    season = int(info.get("season") or 0)
    expected = info.get("expected")
    count = f"{len(present)}/{int(expected)}" if isinstance(expected, int) and expected > 0 else str(len(present))
    return _h(f"📺 Jellyfin already has {count} episodes of S{season:02d} ({shown}) — approving replaces them "
              "with this pack")


def vpn_card_line(vpn: Any) -> str:
    """`🔒 qBittorrent VPN: live · <full exit IP> · city, region, country · checked HH:MM` or the NOT-live line.
    `vpn` is a vpn.VpnStatus (duck-typed). Never shows the home IP."""
    if vpn is None:
        return "⚠️ qBittorrent VPN: NOT live (VPN check not configured)"
    if not getattr(vpn, "ok", False):
        reasons = "; ".join(getattr(vpn, "reasons", None) or []) or "check failed"
        return f"⚠️ qBittorrent VPN: NOT live ({_hr(reasons, 300)})"
    loc = ", ".join(x for x in (getattr(vpn, "city", None), getattr(vpn, "region", None),
                                getattr(vpn, "country", None)) if x) or "region unknown"
    checked = getattr(vpn, "checked_at", 0.0) or 0.0
    when = datetime.fromtimestamp(checked).strftime("%H:%M") if checked else "?"
    return f"🔒 qBittorrent VPN: live · {_h(getattr(vpn, 'vpn_ip', None) or 'unknown')} · {_h(loc)} · checked {when}"


def tg_card_html(req: RequestRow, kind: ApprovalKind | str, body: Mapping[str, Any], *, dry_run: bool = False,
                 vpn: Any = None) -> str:
    """Approval card text (HTML) for one approval kind. `vpn` (VpnStatus) adds the VPN line on proposal cards."""
    k = ApprovalKind(kind)
    pid = _h(req.public_id)
    header = _KIND_HEADER.get(k, _KIND_TITLE[k])
    lines = [f"<b>{header} · {pid}</b>"]
    if k in (ApprovalKind.REQUEST, ApprovalKind.EXCEPTION):
        title = body.get("title", req.title)
        year = body.get("year", req.year)
        season = body.get("season", req.season)
        episode = body.get("episode", req.data.get("episode"))
        who = f"requested by {_h(body.get('requester', req.requester_name))} ({_h(body.get('source', req.source))})"
        lines.append(f"<b>{_h(media_label(str(title), year, season, episode))}</b> · {who}")
        lines.append("")
        rel = body.get("release") if isinstance(body.get("release"), Mapping) else {}
        lines += _release_card_lines(rel, body)
        policy = _policy_line(body.get("policy_checks"))
        if policy:
            lines.append(policy)
        existing = _existing_episodes_line(body.get("existing_episodes"))
        if existing:
            lines.append(existing)
        if k is ApprovalKind.EXCEPTION:
            vio = _violation_lines(body.get("violations"))
            if vio:
                lines.append("Violations:")
                lines += vio
        lines.append(vpn_card_line(vpn))
    elif k is ApprovalKind.IDENTITY:
        lines.append(f"Request: {_h(req_label(req))} · {_h(req.state)}")
        ident = body.get("identity") or {}
        lines.append(f"Candidate: <b>{_h(ident.get('title', '?'))}</b> ({_h(ident.get('year') or '?')})")
        ids = [f"{name} {_h(ident[key])}" for name, key in (("TMDB", "tmdb_id"), ("TVDB", "tvdb_id"),
                                                            ("IMDb", "imdb_id")) if ident.get(key)]
        if ids:
            lines.append(" · ".join(ids))
        overview = ident.get("overview")
        if overview:
            lines.append(f"<i>{_hr(overview, 240)}</i>")
        others = body.get("candidates")
        if isinstance(others, Sequence) and not isinstance(others, str) and len(others) > 1:
            lines.append(f"({len(others)} candidates matched)")
    elif k is ApprovalKind.CANCEL:
        lines.append(f"Request: {_h(req_label(req))} · {_h(req.state)}")
        lines.append(CANCEL_CONSEQUENCE + (DRY_RUN_SUFFIX if dry_run else ""))
    elif k is ApprovalKind.RETRY:
        lines.append(f"Request: {_h(req_label(req))} · {_h(req.state)}")
        if req.error_code:
            lines.append(f"Last error: {_h(req.error_code)}")
        lines.append("Approving searches again for a qualifying release.")
    elif k is ApprovalKind.ALTERNATIVE:
        lines.append(f"Request: {_h(req_label(req))} · {_h(req.state)}")
        if isinstance(body.get("release"), Mapping):
            lines += _release_card_lines(body["release"], body)
        if req.state_enum in APPROVAL_STATES:
            lines.append(ALTERNATIVE_APPROVAL_CONSEQUENCE)
        else:
            lines.append(ALTERNATIVE_CONSEQUENCE + (DRY_RUN_SUFFIX if dry_run else ""))
    for key in ("reason", "summary", "note"):
        if body.get(key):
            lines.append(f"{key.capitalize()}: {_hr(body[key], 400)}")
    if dry_run:
        lines.append("<i>DRY RUN: nothing will be grabbed or written.</i>")
    return _clip("\n".join(lines))


def tg_card_outcome_html(card_html: str, result: str) -> str:
    """Card text after a decision: original + outcome line (keyboard removed by the caller)."""
    tail = f"\n\n<b>→ {_h(result)}</b>"
    room = TG_MAX - len(tail)
    return _cut(card_html, room) + tail


def card_closes_on(result: str) -> bool:
    """Whether a decision result means the card's buttons are spent."""
    return not result.startswith(("Invalid", "Not authorized"))


def tg_alert_html(text: str, req: RequestRow | None = None) -> str:
    head = "<b>Jellykeeperr alert</b>"
    if req is not None:
        head += f" · {_h(req.public_id)} {_h(req_label(req))}"
    return _clip(f"{head}\n{_hr(text, 3500)}")


def tg_status_html(req: RequestRow) -> str:
    st = req.state_enum
    lines = [
        f"<b>{_h(req.public_id)}</b> {_h(req_label(req))}",
        f"Type: {_h(req.media_type)} · Source: {_h(req.source)} · Requester: {_h(req.requester_name)}",
        f"State: <b>{_h(st.value)}</b> ({_h(PUBLIC_LABEL[st])})",
    ]
    if req.progress is not None:
        lines.append(f"Progress: {_h(progress_bar(req.progress))}")
    if req.eta_seconds is not None:
        lines.append(f"ETA: {humanize_eta(req.eta_seconds)}")
    if req.release_title:
        lines.append(f"Release: <code>{_h(str(req.release_title)[:200])}</code>")
    ids = [f"{n} {_h(req.data.get(k))}" for n, k in (("TMDB", "tmdb_id"), ("TVDB", "tvdb_id"),
                                                     ("IMDb", "imdb_id")) if req.data.get(k)]
    if ids:
        lines.append(" · ".join(ids))
    if req.error_code or req.error_message:
        lines.append(f"Error: {_h(req.error_code or '-')} {_hr(req.error_message, 400)}".rstrip())
    if req.subtitle_status:
        lines.append(f"Subtitles: {_h(req.subtitle_status)}")
    if req.retries:
        lines.append(f"Retries: {_h(req.retries)}")
    return _clip("\n".join(lines))


def tg_request_line(req: RequestRow) -> str:
    st = req.state_enum
    s = f"<b>{_h(req.public_id)}</b> {_h(req_label(req))} · {_h(st.value)}"
    if st in (S.DOWNLOADING, S.STALLED) and req.progress is not None:
        s += f" {int((progress_fraction(req.progress) or 0) * 100)}%"
        if st is S.DOWNLOADING:
            s += f" ETA {humanize_eta(req.eta_seconds)}"
    return s


def tg_list_html(title: str, reqs: Sequence[RequestRow], *, empty: str) -> str:
    if not reqs:
        return _h(empty)
    return _clip("\n".join([f"<b>{_h(title)}</b> ({len(reqs)})", *(tg_request_line(r) for r in reqs)]))


def tg_errors_html(reqs: Sequence[RequestRow]) -> str:
    if not reqs:
        return "No failed requests."
    lines = [f"<b>Last {len(reqs)} failed</b>"]
    for r in reqs:
        lines.append(f"<b>{_h(r.public_id)}</b> {_h(req_label(r))} · {_h(r.error_code or '-')}")
        if r.error_message:
            lines.append(f"  {_hr(r.error_message, 200)}")
    return _clip("\n".join(lines))


def _fmt_value(v: Any) -> str:
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, Mapping):
        return ", ".join(f"{_h(k)}={_fmt_value(x)}" for k, x in list(v.items())[:12])
    if isinstance(v, (list, tuple)):
        return ", ".join(_fmt_value(x) for x in list(v)[:12])
    return _hr(v, 200)


def tg_health_html(state: str, summary: Mapping[str, Any]) -> str:
    lines = [f"<b>Availability:</b> {_h(state)}"]
    for k, v in list((summary or {}).items())[:40]:
        lines.append(f"{_h(k)}: {_fmt_value(v)}")
    return _clip("\n".join(lines))


def tg_help_html() -> str:
    return (
        "<b>Jellykeeperr owner commands</b>\n"
        "/pending — re-send pending approval cards (incl. undeliverable ones)\n"
        "/active — all active requests\n"
        "/status &lt;Rid&gt; — request details\n"
        "/cancel &lt;Rid&gt; — propose cancellation (confirm with the buttons); also rejects a request "
        "waiting on an exception decision\n"
        "/retry &lt;Rid&gt; — propose a retry (failed requests)\n"
        "/alt &lt;Rid&gt; — propose an alternative release (awaiting approval, queued, downloading, stalled, failed)\n"
        "/health — service availability\n"
        "/errors — last 10 failed requests\n"
        "/say — post as the bot in Discord (/say lists the channels; nobody is pinged)\n"
        "/help — this message\n"
        "Any other text is sent to Hermes (when online)."
    )
