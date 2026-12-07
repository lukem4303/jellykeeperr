"""Hard identity check: indexers report the same IMDb id in different shapes."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from jellybot.services.normalize import normalize_prowlarr
from jellybot.workers.pipeline import identity_ok


def _movie(**kw):
    base = {"media_type": "movie", "title": "Nosferatu", "canonical_title": "Nosferatu", "year": 1922,
            "tmdb_id": 653, "imdb_id": "tt0013442", "tvdb_id": None}
    base.update(kw)
    return SimpleNamespace(**base)


def _raw(**kw):
    base = {"guid": "g", "title": "Nosferatu (1922) 1080p BluRay x264-GROUP", "size": 1_200_000_000,
            "seeders": 41, "indexer": "Example Indexer"}
    base.update(kw)
    return base


@pytest.mark.parametrize("imdb", [13442, "13442", "0013442", "tt0013442", "TT0013442"])
def test_imdb_id_shapes_match(imdb):
    raw = _raw(imdbId=imdb)
    assert identity_ok(_movie(), raw, normalize_prowlarr(raw))


def test_imdb_mismatch_and_blank_ids():
    raw = _raw(imdbId=12345)
    assert not identity_ok(_movie(), raw, normalize_prowlarr(raw))
    blank = _raw(imdbId=0, tmdbId=0)  # no ids: falls back to title + year
    assert identity_ok(_movie(), blank, normalize_prowlarr(blank))
