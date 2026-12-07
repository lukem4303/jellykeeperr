from __future__ import annotations

import pytest

from jellybot import approvals, db, policy
from jellybot.models import (
    ApprovalKind,
    ApprovalStatus,
    Codec,
    EventCode,
    MediaType,
    RequestSource,
    Severity,
)
from jellybot.models import (
    RequestState as S,
)
from jellybot.sanitize import redact, register_secret
from jellybot.state_machine import IllegalTransition, check_transition

from .conftest import GB, rel

# --- policy -------------------------------------------------------------------

def movie_policy(**kw):
    return policy.Policy(media_type=MediaType.MOVIE, expected_year=2020, **kw)


def tv_policy(**kw):
    return policy.Policy(media_type=MediaType.TV, expected_season=2, **kw)


def test_hevc_preferred_over_h264():
    r = policy.rank([rel(guid="a", codec=Codec.H264), rel(guid="b", codec=Codec.HEVC)], movie_policy())
    assert r.selected.candidate.guid == "b"


def test_seeders_threshold_and_unknown_do_not_qualify():
    r = policy.rank([rel(guid="a", seeders=19), rel(guid="b", seeders=None)], movie_policy())
    assert r.selected is None
    assert {v.rule for n in r.near_misses for v in n.violations} == {"seeders"}


def test_movie_size_strictly_under_threshold():
    r = policy.rank([rel(size_bytes=5 * GB)], movie_policy())
    assert r.selected is None and r.near_misses[0].violations[0].rule == "size"
    assert policy.rank([rel(size_bytes=5 * GB - 1)], movie_policy()).selected


def test_cam_and_unsafe_files_hard_excluded_never_near_miss():
    r = policy.rank([rel(guid="a", source="cam"), rel(guid="b", file_extensions=(".mkv", ".exe"))], movie_policy())
    assert r.selected is None and not r.near_misses and len(r.excluded) == 2


def test_year_and_season_mismatch_excluded():
    assert policy.rank([rel(year=2011)], movie_policy()).excluded
    tv = rel(full_season=True, season_number=3, year=None)
    assert policy.rank([tv], tv_policy()).excluded


def test_tv_smallest_full_season_pack_with_codec_priority():
    cands = [
        rel(guid="big-hevc", full_season=True, season_number=2, size_bytes=9 * GB),
        rel(guid="small-hevc", full_season=True, season_number=2, size_bytes=6 * GB),
        rel(guid="tiny-h264", full_season=True, season_number=2, size_bytes=4 * GB, codec=Codec.H264),
        rel(guid="episode", full_season=False, season_number=2, size_bytes=1 * GB),
    ]
    r = policy.rank(cands, tv_policy())
    assert r.selected.candidate.guid == "small-hevc"
    assert [n.candidate.guid for n in r.near_misses] == ["episode"]


def test_720p_is_near_miss_not_silently_accepted():
    r = policy.rank([rel(resolution=720)], movie_policy())
    assert r.selected is None and r.near_misses[0].violations[0].rule == "resolution"


def test_ranking_is_deterministic_and_dedupes():
    cands = [rel(guid="a"), rel(guid="a"), rel(guid="b")]
    r1 = policy.rank(cands, movie_policy())
    r2 = policy.rank(list(reversed(cands)), movie_policy())
    assert [x.candidate.guid for x in r1.qualifying] == [x.candidate.guid for x in r2.qualifying]
    assert len(r1.qualifying) == 2


# --- state machine --------------------------------------------------------------

def test_cannot_skip_approval():
    """Nothing reaches the download states without an owner-approval state in between."""
    with pytest.raises(IllegalTransition):
        check_transition(S.SEARCHING, S.GRABBING)
    with pytest.raises(IllegalTransition):
        check_transition(S.SEARCHING, S.QUEUED)
    with pytest.raises(IllegalTransition):
        check_transition(S.AWAITING_APPROVAL, S.QUEUED)
    with pytest.raises(IllegalTransition):
        check_transition(S.RESOLVING, S.GRABBING)


def test_grabbing_is_reachable_only_from_approval_states():
    from jellybot.state_machine import APPROVAL_STATES, TRANSITIONS

    sources = {src for src, dst in TRANSITIONS.items() if S.GRABBING in dst}
    assert sources and sources <= APPROVAL_STATES == {S.AWAITING_APPROVAL, S.AWAITING_EXCEPTION}
    assert S.AWAITING_APPROVAL not in TRANSITIONS[S.RESOLVING]


def test_missing_subtitles_cannot_fail_playable_media():
    with pytest.raises(IllegalTransition):
        check_transition(S.CHECKING_SUBTITLES, S.FAILED)


# --- approvals ------------------------------------------------------------------

SECRET = b"k" * 32


def test_callback_roundtrip_and_tamper():
    data = approvals.encode_callback(SECRET, "ok", "abcdef0123456789")
    assert approvals.decode_callback(SECRET, data).token == "abcdef0123456789"
    assert approvals.decode_callback(b"x" * 32, data) is None
    assert approvals.decode_callback(SECRET, data.replace(":ok:", ":no:")) is None
    assert approvals.decode_callback(SECRET, "garbage") is None


def test_owner_check_requires_both_ids():
    assert approvals.is_owner(1, 1, owner_user_id=1, owner_chat_id=1)
    assert not approvals.is_owner(1, 2, owner_user_id=1, owner_chat_id=1)
    assert not approvals.is_owner(2, 1, owner_user_id=1, owner_chat_id=1)
    assert not approvals.is_owner(0, 0, owner_user_id=0, owner_chat_id=0)


async def _new(repo, key="discord:1", title="Nosferatu", year=1922, season=None, mt=MediaType.MOVIE):
    return await repo.create(source=RequestSource.DISCORD, idempotency_key=key, requester_id="u1",
                             requester_name="user", media_type=mt, title=title, year=year, season=season)


async def test_approval_single_use_and_replay_rejected(repo):
    r = await _new(repo)
    payload = {"request_id": r.id, "title": "Nosferatu"}
    tok = await repo.create_approval(r.id, ApprovalKind.REQUEST, payload, approvals.payload_hash(payload),
                                     proposed_by="system", ttl_s=60)
    await repo.decide_approval(tok, ApprovalStatus.APPROVED, decided_by="owner:111")
    with pytest.raises(db.ApprovalNotPending):
        await repo.decide_approval(tok, ApprovalStatus.APPROVED, decided_by="owner:111")


async def test_changed_proposal_supersedes_old_token(repo):
    r = await _new(repo)
    t1 = await repo.create_approval(r.id, ApprovalKind.EXCEPTION, {"guid": "a"}, "h1", proposed_by="system", ttl_s=60)
    await repo.create_approval(r.id, ApprovalKind.EXCEPTION, {"guid": "b"}, "h2", proposed_by="system", ttl_s=60)
    with pytest.raises(db.ApprovalNotPending):
        await repo.decide_approval(t1, ApprovalStatus.APPROVED, decided_by="owner:111")


async def test_expired_approval_rejected(repo):
    r = await _new(repo)
    tok = await repo.create_approval(r.id, ApprovalKind.REQUEST, {}, "h", proposed_by="system", ttl_s=-1)
    with pytest.raises(db.ApprovalNotPending):
        await repo.decide_approval(tok, ApprovalStatus.APPROVED, decided_by="owner:111")


# --- requests -------------------------------------------------------------------

async def test_idempotent_create_and_duplicate_detection(repo):
    a = await _new(repo, key="discord:1")
    b = await _new(repo, key="discord:1")
    assert a.id == b.id and a.public_id == "R1"
    with pytest.raises(db.DuplicateRequest):
        await _new(repo, key="discord:2", title="nosferatu")
    # different season of the same show is not a duplicate
    await _new(repo, key="discord:3", title="Flash Gordon", year=1954, season=1, mt=MediaType.TV)
    await _new(repo, key="discord:4", title="Flash Gordon", year=1954, season=2, mt=MediaType.TV)


async def test_transition_compare_and_set(repo):
    r = await _new(repo)
    await repo.transition(r.id, S.SEARCHING, actor="owner:111", expect=S.RESOLVING)
    with pytest.raises(db.StaleState):
        await repo.transition(r.id, S.SEARCHING, actor="owner:111", expect=S.RESOLVING)


async def test_state_survives_restart(settings):
    conn = await db.connect(settings.db_path)
    repo = db.Repo(conn)
    r = await _new(repo)
    await repo.transition(r.id, S.SEARCHING, actor="t")
    await repo.update_fields(r.id, download_id="ABC123")
    await conn.close()
    conn2 = await db.connect(settings.db_path)
    try:
        row = await db.Repo(conn2).get(r.id)
        assert row.state == S.SEARCHING.value and row.download_id == "ABC123"
    finally:
        await conn2.close()


async def test_event_dedup_cooldown(repo):
    kw = {"code": EventCode.DOWNLOAD_STALLED, "severity": Severity.WARNING, "request_id": None, "state": "stalled",
              "payload": {}, "fingerprint": "fp1", "cooldown_s": 600}
    assert await repo.enqueue_event(**kw)
    assert await repo.enqueue_event(**kw) is None


# --- sanitize -------------------------------------------------------------------

def test_redaction():
    register_secret("supersecretvalue")
    out = redact("GET http://10.0.0.5:7878/api?apikey=abc123 failed supersecretvalue /data/media/x.mkv")
    assert "10.0.0.5" not in out and "abc123" not in out and "supersecretvalue" not in out
    assert "/data/media" not in out


async def test_sibling_approvals_coexist(repo):
    r = await _new(repo)
    t1 = await repo.create_approval(r.id, ApprovalKind.IDENTITY, {"o": 1}, "h1", proposed_by="system", ttl_s=60)
    t2 = await repo.create_approval(r.id, ApprovalKind.IDENTITY, {"o": 2}, "h2", proposed_by="system", ttl_s=60,
                                    supersede=False)
    assert {a["token"] for a in await repo.pending_approvals()} == {t1, t2}


@pytest.mark.parametrize(("text", "leak"), [
    ("Authorization: Bearer abcdefghijklmnop123", "abcdefghijklmnop123"),
    ('Authorization: MediaBrowser Token="deadbeefcafe1234"', "deadbeefcafe1234"),
    ("headers={'authorization': 'Basic dXNlcjpwYXNzd29yZA=='}", "dXNlcjpwYXNzd29yZA"),
    ("sent Bearer zzzzzzzzzzzzzzzz upstream", "zzzzzzzzzzzzzzzz"),
    ("GET /api?apikey=abc123&x=1", "abc123"),
    ("password=hunter22", "hunter22"),
    ("X-Api-Key: 0123456789abcdef", "0123456789abcdef"),
    ("token: s3cr3tvalue", "s3cr3tvalue"),
])
def test_redaction_patterns(text, leak):
    assert leak not in redact(text, keep_paths=True)


def test_redaction_keeps_plain_prose():
    assert redact("telegram token not configured", keep_paths=True) == "telegram token not configured"


@pytest.mark.parametrize(("text", "leak"), [
    ("bot 123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw2 failed", "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw2"),
    ("connect [fe80::1]:8080 refused", "fe80::1"),
    ("addr 2001:db8:85a3::8a2e:370:7334 down", "2001:db8"),
])
def test_redaction_review_f11(text, leak):
    assert leak not in redact(text)


def test_redaction_keeps_times():
    assert "12:30:45" in redact("time 12:30:45 ok")


def test_movies_prefer_most_seeds_among_qualifying():
    r = policy.rank([rel(guid="hevc", codec=Codec.HEVC, seeders=25), rel(guid="h264", codec=Codec.H264, seeders=900),
                     rel(guid="toofew", seeders=10)], movie_policy())
    assert r.selected.candidate.guid == "h264"          # most seeds wins
    assert "toofew" in [n.candidate.guid for n in r.near_misses]  # still must meet the >= 20 seed rule
