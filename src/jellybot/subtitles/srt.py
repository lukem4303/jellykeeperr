"""Strict SubRip (.srt) content validation.

Jellykeeperr only ever writes original SubRip files. This module decides whether a
downloaded payload *is* SubRip, by content, independent of any file name the
provider reported. Anything else (ASS/SSA, WebVTT, MicroDVD, SAMI, TTML,
VobSub, PGS, archives, other encodings) is rejected; nothing is ever converted.

Reasons are stable codes (module constants) so callers and tests can rely on them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# --- stable reason codes ---------------------------------------------------------
OK = "ok"
EMPTY = "empty"
TOO_LARGE = "too_large"
BINARY = "binary"  # NUL / control bytes, archives, images
VOBSUB = "vobsub"  # MPEG-PS (.sub/.idx)
PGS = "pgs"  # Blu-ray .sup
NOT_UTF8 = "not_utf8"
ASS_SSA = "ass_ssa"
WEBVTT = "webvtt"
MICRODVD = "microdvd"
SAMI_HTML = "sami_html"
TTML = "ttml"
DOT_TIMESTAMPS = "dot_timestamps"  # hh:mm:ss.mmm (VTT-ish), not SubRip
TOO_FEW_CUES = "too_few_cues"
MALFORMED = "malformed"  # < 90% of blocks are valid cues
TIMESTAMPS_UNORDERED = "timestamps_unordered"
NOT_ENGLISH = "not_english"

MIN_CUES = 3
MIN_VALID_RATIO = 0.9
MAX_UNORDERED_RATIO = 0.1


@dataclass(frozen=True, slots=True)
class SrtCheck:
    ok: bool
    reason: str
    cue_count: int = 0


_TS = r"(\d{1,3}):([0-5]\d):([0-5]\d),(\d{3})"
_TIMING = re.compile(rf"^{_TS}\s*-->\s*{_TS}(?:\s+.*)?$")  # optional SubRip position suffix (X1:.. Y2:..)
_DOT_TIMING = re.compile(r"^\d{1,3}:\d{2}:\d{2}\.\d{3}\s*-->\s*\d{1,3}:\d{2}:\d{2}\.\d{3}")
_INDEX = re.compile(r"^\d{1,7}$")
_MICRODVD = re.compile(r"^\{\d+\}\{\d*\}", re.MULTILINE)
_ASS_LINE = re.compile(r"^\s*(?:Dialogue|Comment|Style|Format)\s*:", re.MULTILINE | re.IGNORECASE)
_ASS_SECTION = re.compile(r"^\s*\[(?:Script Info|V4\+? Styles|Events)\]", re.MULTILINE | re.IGNORECASE)
_SAMI = re.compile(r"<\s*(?:SAMI|html|body|SYNC\s)", re.IGNORECASE)
_TTML = re.compile(r"<\?xml|<\s*tt[\s>]|<\s*transcript", re.IGNORECASE)
_CTRL = re.compile(r"[\x01-\x08\x0e-\x1f\x7f]")
_BLANK_SPLIT = re.compile(r"\n[ \t]*\n")
_WORD = re.compile(r"[a-z']+")

# Very common English function words; used only as a mislabel guard.
_EN_WORDS = frozenset({
    "the", "you", "i", "to", "a", "and", "is", "it", "of", "that", "what", "in", "me", "this", "we", "be", "have",
    "for", "not", "your", "on", "no", "my", "don't", "i'm", "it's", "are", "was", "he", "do", "with", "just", "can",
    "know", "all", "so", "get", "but", "they", "there", "here", "she", "him", "her", "like", "right", "come", "go",
    "yes", "oh", "will", "up", "out", "if", "at", "about", "now", "how", "one", "well", "want", "gonna", "why",
    "who",
})


def _ms(h: str, m: str, s: str, ms: str) -> int:
    return ((int(h) * 60 + int(m)) * 60 + int(s)) * 1000 + int(ms)


def _binary_kind(data: bytes) -> str | None:
    head = data[:16]
    if head.startswith(b"PG"):
        return PGS
    if head.startswith((b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3")):
        return VOBSUB
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):  # UTF-16 BOM
        return NOT_UTF8
    if head.startswith((b"PK\x03\x04", b"\x1f\x8b", b"Rar!", b"7z\xbc\xaf", b"\x89PNG", b"%PDF")):
        return BINARY
    if b"\x00" in data:
        return BINARY
    return None


def _sniff_other_format(text: str) -> str | None:
    head = text[:8192]
    first = head.lstrip()
    if first[:6].upper() == "WEBVTT":
        return WEBVTT
    if first.startswith("# VobSub"):
        return VOBSUB
    if _ASS_SECTION.search(head) or len(_ASS_LINE.findall(head)) >= 2:
        return ASS_SSA
    if _MICRODVD.search(head):
        return MICRODVD
    if _SAMI.search(head):
        return SAMI_HTML
    if _TTML.search(head):
        return TTML
    return None


def looks_english(text: str, *, min_words: int = 50, min_ratio: float = 0.15) -> bool:
    """Heuristic mislabel guard. Too little text to judge -> True (do not reject)."""
    words = _WORD.findall(text.lower())
    if len(words) < min_words:
        return True
    hits = sum(1 for w in words if w in _EN_WORDS)
    return hits / len(words) >= min_ratio


def validate_srt(data: bytes, *, max_bytes: int, expect_english: bool = False) -> SrtCheck:
    """Validate that `data` is an original UTF-8 SubRip file. Never transforms it."""
    if not data or not data.strip():
        return SrtCheck(False, EMPTY)
    if len(data) > max_bytes:
        return SrtCheck(False, TOO_LARGE)
    kind = _binary_kind(data)
    if kind:
        return SrtCheck(False, kind)
    raw = data[3:] if data.startswith(b"\xef\xbb\xbf") else data
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return SrtCheck(False, NOT_UTF8)
    if len(_CTRL.findall(text)) > max(2, len(text) // 1000):
        return SrtCheck(False, BINARY)
    other = _sniff_other_format(text)
    if other:
        return SrtCheck(False, other)

    text = text.replace("\r\n", "\n").replace("\r", "\n").strip("\n \t")
    blocks = [b for b in _BLANK_SPLIT.split(text) if b.strip()]
    valid = dot = unordered = 0
    prev_start = -1
    for block in blocks:
        lines = [ln.strip() for ln in block.split("\n")]
        while lines and not lines[0]:
            lines.pop(0)
        if len(lines) < 2 or not _INDEX.match(lines[0]):
            continue
        m = _TIMING.match(lines[1])
        if not m:
            if _DOT_TIMING.match(lines[1]):
                dot += 1
            continue
        start, end = _ms(*m.groups()[:4]), _ms(*m.groups()[4:])
        if start > end or not any(ln for ln in lines[2:]):
            continue
        if start < prev_start:
            unordered += 1
        prev_start = start
        valid += 1

    if dot and dot >= valid:
        return SrtCheck(False, DOT_TIMESTAMPS, valid)
    if valid < MIN_CUES:
        return SrtCheck(False, TOO_FEW_CUES, valid)
    if valid / len(blocks) < MIN_VALID_RATIO:
        return SrtCheck(False, MALFORMED, valid)
    if unordered / valid > MAX_UNORDERED_RATIO:
        return SrtCheck(False, TIMESTAMPS_UNORDERED, valid)
    if expect_english and not looks_english(text):
        return SrtCheck(False, NOT_ENGLISH, valid)
    return SrtCheck(True, OK, valid)
