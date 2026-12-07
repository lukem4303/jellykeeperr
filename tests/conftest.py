from __future__ import annotations

import pytest

from jellybot import db
from jellybot.config import Settings
from jellybot.models import Codec, ReleaseCandidate

GB = 1024**3


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        _env_file=None,
        data_dir=str(tmp_path),
        db_path=str(tmp_path / "t.sqlite3"),
        telegram_owner_user_id=111,
        telegram_owner_chat_id=111,
    )


@pytest.fixture
async def repo(settings):
    conn = await db.connect(settings.db_path)
    try:
        yield db.Repo(conn)
    finally:
        await conn.close()


def rel(**kw) -> ReleaseCandidate:
    base = {
        "guid": "g1", "indexer_id": 1, "title": "Movie.2020.1080p.WEB-DL.x265", "size_bytes": 2 * GB, "seeders": 50,
        "resolution": 1080, "codec": Codec.HEVC, "source": "webdl", "languages": ("english",), "year": 2020,
    }
    base.update(kw)
    return ReleaseCandidate(**base)
