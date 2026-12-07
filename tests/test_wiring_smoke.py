"""Boot the fully wired app with no external services and shut it down cleanly."""
from __future__ import annotations

import asyncio
import socket

from jellybot import db
from jellybot.models import Availability
from jellybot.wiring import build


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def test_app_boots_offline_and_stops(settings):
    port = _free_port()
    settings.api_host = "127.0.0.1"
    settings.api_port = port
    settings.lmstudio_url = "http://127.0.0.1:9"
    settings.hermes_health_url = "http://127.0.0.1:9/health"
    settings.hermes_webhook_url = "http://127.0.0.1:9/webhooks/jellybot"
    settings.discord_enabled = False
    settings.health_poll_interval_s = 1
    conn = await db.connect(settings.db_path)
    stop = asyncio.Event()
    app = await build(settings, db.Repo(conn), stop)
    app.core.set_callback_secret(b"x" * 32)
    await app.start()
    assert app.core.availability.state is Availability.OFFLINE
    tasks = [asyncio.create_task(f()) for f in app.loops.values()]
    await asyncio.sleep(1.0)
    # API answers /healthz without auth
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(b"GET /healthz HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
    await w.drain()
    head = (await r.read(200)).decode()
    w.close()
    assert " 200 " in head.splitlines()[0]
    stop.set()
    done, pending = await asyncio.wait(tasks, timeout=15)
    assert not pending, [t for t in pending]
    for t in done:
        assert t.exception() is None, t.exception()
    await app.close()
    await conn.close()
