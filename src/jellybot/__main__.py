"""Process entry point: wire everything, supervise workers, shut down cleanly."""

from __future__ import annotations

import asyncio
import logging
import secrets
import signal
from collections.abc import Awaitable, Callable

from . import db
from .config import Settings, get_settings
from .core import Core
from .sanitize import redact, register_secret

log = logging.getLogger("jellybot")


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record), keep_paths=True, limit=4000)


def setup_logging(level: str) -> None:
    h = logging.StreamHandler()
    h.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [h]
    root.setLevel(level.upper())
    for noisy in ("httpx", "httpcore", "discord.gateway", "telegram.ext", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def register_all_secrets(s: Settings) -> None:
    for name in type(s).model_fields:
        v = getattr(s, name)
        if hasattr(v, "get_secret_value"):
            register_secret(v.get_secret_value())


async def load_callback_secret(s: Settings, repo: db.Repo) -> bytes:
    configured = s.callback_secret.get_secret_value()
    if configured:
        return configured.encode()
    stored = await repo.kv_get("callback_secret")
    if not stored:
        stored = secrets.token_hex(32)
        await repo.kv_set("callback_secret", stored)
    register_secret(stored)
    return stored.encode()


async def supervise(name: str, factory: Callable[[], Awaitable[None]], stop: asyncio.Event) -> None:
    """Run a long-lived coroutine; restart it with backoff if it crashes. Never kills the process."""
    delay = 5.0
    while not stop.is_set():
        try:
            await factory()
            if stop.is_set():
                return
            log.warning("%s exited; restarting in %.0fs", name, delay)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("%s crashed; restarting in %.0fs", name, delay)
        try:
            await asyncio.wait_for(stop.wait(), timeout=delay)
        except TimeoutError:
            pass
        delay = min(delay * 2, 300.0)


async def amain() -> None:
    s = get_settings()
    setup_logging(s.log_level)
    register_all_secrets(s)
    log.info("Jellykeeperr starting (dry_run=%s)", s.dry_run)

    conn = await db.connect(s.db_path)
    repo = db.Repo(conn)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    from .wiring import build  # assembled from the stream modules

    app = await build(s, repo, stop)
    core: Core = app.core
    core.set_callback_secret(await load_callback_secret(s, repo))

    await app.start()
    tasks = [asyncio.create_task(supervise(n, f, stop), name=n) for n, f in app.loops.items()]
    log.info("Jellykeeperr running: %s", ", ".join(app.loops))
    await stop.wait()
    log.info("Jellykeeperr stopping")
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await app.close()
    await conn.close()


def main() -> None:
    asyncio.run(amain())


if __name__ == "__main__":
    main()
