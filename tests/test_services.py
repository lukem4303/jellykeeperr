

async def test_qbit_matches_hybrid_torrent_by_v1_hash(settings):
    import httpx
    import respx
    from pydantic import SecretStr

    from jellybot.services.qbittorrent import QbitClient

    settings.qbit_url, settings.qbit_username, settings.qbit_password = "http://qb.test", "u", SecretStr("p")
    v1, v2 = "87c675532a5d35c3334e76345ddadae72588f388", "01843187f9c2" + "0" * 52
    t = {"hash": v2[:40], "infohash_v1": v1, "infohash_v2": v2, "progress": 0.5, "eta": 60, "state": "downloading",
         "name": "Metropolis 1927"}
    with respx.mock(base_url="http://qb.test") as r:
        r.post("/api/v2/auth/login").mock(return_value=httpx.Response(200, text="Ok."))
        r.get("/api/v2/torrents/info", params={"hashes": v1}).mock(return_value=httpx.Response(200, json=[]))
        r.get("/api/v2/torrents/info").mock(return_value=httpx.Response(200, json=[t]))
        got = await QbitClient(settings).torrents([v1.upper()])
    assert got[v1].progress == 0.5 and got[v1].hash == v1
