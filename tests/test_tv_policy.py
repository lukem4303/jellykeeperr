"""TV season-pack policy (owner rules, docs/REQUEST_FLOW.md section 7): complete packs only, <= 25 GiB,
1080p preferred, 720p only when no qualifying 1080p exists. Movies stay 1080p only."""

from __future__ import annotations

from jellybot import policy
from jellybot.models import Codec, MediaType, ReleaseCandidate

GB = 1024**3


def tv(**kw) -> policy.Policy:
    base = {"media_type": MediaType.TV, "expected_season": 3, "fallback_resolution": 720}
    base.update(kw)
    return policy.Policy(**base)


def pack(guid: str, *, res: int = 1080, size: int = 12 * GB, seeders: int = 50, full_season: bool = True,
         codec: Codec = Codec.HEVC, source: str = "webdl") -> ReleaseCandidate:
    return ReleaseCandidate(
        guid=guid, indexer_id=1, title=f"Show.S03.{res}p.{source}", size_bytes=size, seeders=seeders,
        resolution=res, codec=codec, source=source, languages=("english",), protocol="torrent",
        full_season=full_season, season_number=3,
    )


def test_1080p_pack_is_preferred_over_a_smaller_720p_pack():
    result = policy.rank([pack("p720", res=720, size=4 * GB), pack("p1080", size=20 * GB)], tv())
    assert result.selected.candidate.guid == "p1080"
    assert result.fallback_used is False


def test_720p_is_chosen_when_no_1080p_pack_qualifies_and_the_card_is_told_so():
    result = policy.rank([pack("weak1080", seeders=5), pack("p720", res=720, size=4 * GB)], tv())
    assert result.selected.candidate.guid == "p720"
    assert result.selected.violations == []
    assert result.fallback_used is True
    assert [rc.candidate.guid for rc in result.near_misses] == ["weak1080"]  # not offered twice


def test_720p_pack_still_has_to_pass_every_other_rule():
    result = policy.rank([pack("p720-weak", res=720, seeders=5)], tv())
    assert result.selected is None and result.fallback_used is False
    assert [v.rule for v in result.near_misses[0].violations] == ["resolution", "seeders"]


def test_fallback_can_be_disabled():
    result = policy.rank([pack("p720", res=720)], tv(fallback_resolution=0))
    assert result.selected is None


def test_a_26_gib_season_pack_is_rejected():
    result = policy.rank([pack("big", size=26 * GB)], tv())
    assert result.selected is None
    assert [v.rule for v in result.near_misses[0].violations] == ["size"]


def test_a_season_pack_of_exactly_25_gib_is_accepted():
    assert policy.rank([pack("edge", size=25 * GB)], tv()).selected is not None


def test_a_single_episode_is_not_a_season_pack():
    result = policy.rank([pack("episode", full_season=False)], tv())
    assert result.selected is None
    assert [v.rule for v in result.near_misses[0].violations] == ["season_pack"]


def test_movies_stay_1080p_only():
    movie = policy.Policy(media_type=MediaType.MOVIE, expected_year=1922)
    result = policy.rank([ReleaseCandidate(
        guid="m720", indexer_id=1, title="Nosferatu.1922.720p.WEB-DL.x265", size_bytes=2 * GB, seeders=50,
        resolution=720, codec=Codec.HEVC, source="webdl", languages=("english",), protocol="torrent", year=2021)],
        movie)
    assert result.selected is None and result.fallback_used is False
