from __future__ import annotations

import pytest

from jellybot.subtitles import srt
from jellybot.subtitles.srt import validate_srt

MAX = 2 * 1024 * 1024
LINES = [
    "I don't know what you want from me.",
    "We have to go now, before they get here.",
    "<i>It's not like that. Is it?</i>",
    "- Who are you?\n- Just a friend of the family.",
    "Well, I'm gonna need you to come with me.",
    "Yes. That is all I want to know right now.",
]


def make_srt(n: int = 6, *, sep: str = ",", nl: str = "\n", bom: bool = False, lines=LINES) -> bytes:
    blocks = []
    for i in range(n):
        s, e = i * 3, i * 3 + 2
        blocks.append(f"{i + 1}{nl}00:{s // 60:02d}:{s % 60:02d}{sep}100 --> 00:{e // 60:02d}:{e % 60:02d}{sep}900{nl}"
                      + lines[i % len(lines)].replace("\n", nl))
    body = (nl + nl).join(blocks) + nl
    return (b"\xef\xbb\xbf" if bom else b"") + body.encode("utf-8")


def test_accepts_plain_srt():
    r = validate_srt(make_srt(), max_bytes=MAX)
    assert r.ok and r.reason == srt.OK and r.cue_count == 6


def test_accepts_bom_and_crlf_and_english_check():
    r = validate_srt(make_srt(12, nl="\r\n", bom=True), max_bytes=MAX, expect_english=True)
    assert r.ok, r


def test_accepts_position_suffix_and_hour_overflow():
    data = (b"1\n00:00:01,000 --> 00:00:02,000 X1:100 X2:200 Y1:10 Y2:20\nHello\n\n"
            b"2\n00:00:03,000 --> 00:00:04,000\nThere\n\n3\n100:00:05,000 --> 100:00:06,000\nFriend\n")
    assert validate_srt(data, max_bytes=MAX).ok


@pytest.mark.parametrize("data,reason", [
    (b"", srt.EMPTY),
    (b"   \n\n", srt.EMPTY),
    (
        (b"[Script Info]\nTitle: x\n\n[Events]\nFormat: Layer, Start\n"
         b"Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello\n"),
        srt.ASS_SSA,
    ),
    (b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello\n", srt.WEBVTT),
    (b"{0}{25}Hello|world\n{30}{60}Again\n{70}{90}Third\n", srt.MICRODVD),
    (b"<SAMI><BODY><SYNC Start=0><P>Hello</SAMI>", srt.SAMI_HTML),
    (b'<?xml version="1.0"?><tt xmlns="http://www.w3.org/ns/ttml"></tt>', srt.TTML),
    (b"PG\x00\x01\x02\x03\x04\x05\x16\x00\x00", srt.PGS),
    (b"\x00\x00\x01\xba\x44\x00\x04\x00\x04\x01", srt.VOBSUB),
    (b"# VobSub index file, v7 (do not modify this line!)\nsize: 720x480\n", srt.VOBSUB),
    (b"PK\x03\x04\x14\x00\x00\x00", srt.BINARY),
    (b"\x1f\x8b\x08\x00\x00\x00", srt.BINARY),
    (b"1\n00:00:01,000 --> 00:00:02,000\nHel\x00lo\n", srt.BINARY),
])
def test_rejects_other_formats(data, reason):
    r = validate_srt(data, max_bytes=MAX)
    assert not r.ok and r.reason == reason


def test_rejects_vtt_style_dot_timestamps_without_header():
    r = validate_srt(make_srt(sep="."), max_bytes=MAX)
    assert not r.ok and r.reason == srt.DOT_TIMESTAMPS


def test_rejects_oversize():
    data = make_srt(50)
    assert validate_srt(data, max_bytes=len(data)).ok
    r = validate_srt(data, max_bytes=len(data) - 1)
    assert not r.ok and r.reason == srt.TOO_LARGE


def test_rejects_latin1_and_utf16():
    latin = make_srt(lines=["Café au lait, s'il vous plaît."]).decode().encode("latin-1")
    assert validate_srt(latin, max_bytes=MAX).reason == srt.NOT_UTF8
    utf16 = make_srt().decode().encode("utf-16")
    assert validate_srt(utf16, max_bytes=MAX).reason == srt.NOT_UTF8


def test_requires_three_cues_and_text():
    assert validate_srt(make_srt(2), max_bytes=MAX).reason == srt.TOO_FEW_CUES
    no_text = b"1\n00:00:01,000 --> 00:00:02,000\n\n2\n00:00:03,000 --> 00:00:04,000\n\n"
    assert validate_srt(no_text, max_bytes=MAX).reason == srt.TOO_FEW_CUES


def test_rejects_mostly_malformed_blocks():
    good = make_srt(5).decode()
    junk = "\n\n".join(f"garbage block {i}\nnot a cue" for i in range(5))
    r = validate_srt((good + "\n" + junk).encode(), max_bytes=MAX)
    assert not r.ok and r.reason == srt.MALFORMED


def test_tolerates_a_few_bad_blocks():
    good = make_srt(30).decode()
    r = validate_srt((good + "\nstray text\n").encode(), max_bytes=MAX)
    assert r.ok and r.cue_count == 30


def test_rejects_end_before_start_and_unordered():
    bad = b"".join(f"{i}\n00:00:0{i},000 --> 00:00:00,500\nText\n\n".encode() for i in range(1, 6))
    assert validate_srt(bad, max_bytes=MAX).reason == srt.TOO_FEW_CUES
    shuffled = b"".join(f"{i}\n00:00:{s:02d},000 --> 00:00:{s:02d},500\nText\n\n".encode()
                        for i, s in enumerate([50, 10, 40, 5, 30, 1], 1))
    assert validate_srt(shuffled, max_bytes=MAX).reason == srt.TIMESTAMPS_UNORDERED


def test_not_english_only_when_requested():
    es = ["Hola, ¿qué tal? No sé qué quieres de mí, pero tenemos que irnos ahora mismo antes de que lleguen."]
    data = make_srt(10, lines=es)
    assert validate_srt(data, max_bytes=MAX).ok
    assert validate_srt(data, max_bytes=MAX, expect_english=True).reason == srt.NOT_ENGLISH
