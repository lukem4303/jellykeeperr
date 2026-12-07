"""SQLite persistence: schema, migrations and the request/approval/event repository.

Single-writer design: one aiosqlite connection owned by the app, WAL mode.
All state changes go through `Repo.transition()` which enforces the state
machine and writes an audit row in the same transaction.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import aiosqlite

from .models import (
    TERMINAL_STATES,
    ApprovalKind,
    ApprovalStatus,
    EventCode,
    EventDelivery,
    MediaType,
    RequestSource,
    RequestState,
    Severity,
)
from .state_machine import check_transition

MIGRATIONS: list[str] = [
    # v1 ----------------------------------------------------------------------
    """
    CREATE TABLE requests (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        public_id       TEXT NOT NULL UNIQUE,          -- short id shown to users, e.g. "R42"
        idempotency_key TEXT NOT NULL UNIQUE,          -- source + source msg/interaction id
        source          TEXT NOT NULL,
        requester_id    TEXT NOT NULL,                 -- discord user id / telegram id / seerr user id
        requester_name  TEXT NOT NULL,
        media_type      TEXT NOT NULL CHECK (media_type IN ('movie','tv')),
        title           TEXT NOT NULL,
        year            INTEGER,
        season          INTEGER,
        state           TEXT NOT NULL,
        tmdb_id         INTEGER,
        tvdb_id         INTEGER,
        imdb_id         TEXT,
        arr_id          INTEGER,                       -- radarr movie id / sonarr series id
        canonical_title TEXT,
        download_id     TEXT,                          -- torrent hash (upper-case, as *arr reports)
        release_guid    TEXT,
        release_title   TEXT,
        release_indexer_id INTEGER,
        progress        REAL,
        eta_seconds     INTEGER,
        last_progress_at REAL,
        error_code      TEXT,
        error_message   TEXT,                          -- sanitized
        retries         INTEGER NOT NULL DEFAULT 0,
        discord_channel_id TEXT,
        discord_message_id TEXT,
        discord_last_edit_at REAL,
        telegram_message_id INTEGER,
        seerr_request_id INTEGER,
        subtitle_status TEXT,                          -- ok | missing | partial | skipped
        created_at      REAL NOT NULL,
        updated_at      REAL NOT NULL
    );
    CREATE INDEX idx_requests_state ON requests(state);
    CREATE INDEX idx_requests_requester ON requests(source, requester_id);
    CREATE INDEX idx_requests_media ON requests(media_type, tmdb_id, tvdb_id, season);

    CREATE TABLE approvals (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        token         TEXT NOT NULL UNIQUE,            -- random, bound into callback data
        request_id    INTEGER NOT NULL REFERENCES requests(id),
        kind          TEXT NOT NULL,
        status        TEXT NOT NULL,
        payload_hash  TEXT NOT NULL,                   -- hash of the exact proposal
        payload       TEXT NOT NULL,                   -- JSON of the exact proposal
        proposed_by   TEXT NOT NULL,                   -- system | hermes
        decided_by    TEXT,
        decided_at    REAL,
        expires_at    REAL NOT NULL,
        created_at    REAL NOT NULL
    );
    CREATE INDEX idx_approvals_request ON approvals(request_id, status);

    CREATE TABLE events (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id      TEXT NOT NULL UNIQUE,
        fingerprint   TEXT NOT NULL,                   -- request_id + code + state (+ detail key)
        code          TEXT NOT NULL,
        severity      TEXT NOT NULL,
        request_id    INTEGER REFERENCES requests(id),
        state_at_emit TEXT,
        payload       TEXT NOT NULL,                   -- sanitized JSON
        delivery      TEXT NOT NULL,
        attempts      INTEGER NOT NULL DEFAULT 0,
        next_attempt_at REAL NOT NULL,
        response      TEXT,                            -- validated Hermes JSON
        created_at    REAL NOT NULL,
        updated_at    REAL NOT NULL
    );
    CREATE INDEX idx_events_fp ON events(fingerprint, created_at);
    CREATE INDEX idx_events_delivery ON events(delivery, next_attempt_at);

    CREATE TABLE audit (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        at          REAL NOT NULL,
        actor       TEXT NOT NULL,                     -- system | owner:<id> | discord:<id> | hermes
        action      TEXT NOT NULL,
        request_id  INTEGER,
        detail      TEXT
    );

    CREATE TABLE outbox (                              -- notifications with retry
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        channel     TEXT NOT NULL,                     -- discord_status | discord_dm | telegram
        dedupe_key  TEXT NOT NULL UNIQUE,
        request_id  INTEGER,
        payload     TEXT NOT NULL,
        attempts    INTEGER NOT NULL DEFAULT 0,
        next_attempt_at REAL NOT NULL,
        sent_at     REAL,
        created_at  REAL NOT NULL
    );
    CREATE INDEX idx_outbox_pending ON outbox(sent_at, next_attempt_at);

    CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
    """,
    # v2 ----------------------------------------------------------------------
    # Single-episode TV requests (docs/REQUEST_FLOW.md section 8). NULL = whole season (or a movie).
    "ALTER TABLE requests ADD COLUMN episode INTEGER",
]

ACTIVE_STATES = tuple(s.value for s in RequestState if s not in TERMINAL_STATES)


@dataclass(slots=True)
class RequestRow:
    data: dict[str, Any]

    def __getattr__(self, item: str) -> Any:  # convenience: row.title
        try:
            return self.data[item]
        except KeyError as e:
            raise AttributeError(item) from e

    @property
    def state_enum(self) -> RequestState:
        return RequestState(self.data["state"])


class DuplicateRequest(Exception):
    def __init__(self, existing: RequestRow):
        super().__init__(f"duplicate of {existing.data['public_id']}")
        self.existing = existing


async def connect(path: str) -> aiosqlite.Connection:
    conn = await aiosqlite.connect(path, isolation_level=None)
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA journal_mode=WAL")
    await conn.execute("PRAGMA foreign_keys=ON")
    await conn.execute("PRAGMA busy_timeout=5000")
    await migrate(conn)
    return conn


async def migrate(conn: aiosqlite.Connection) -> int:
    cur = await conn.execute("PRAGMA user_version")
    (version,) = await cur.fetchone()
    for i, sql in enumerate(MIGRATIONS[version:], start=version + 1):
        await conn.execute("BEGIN IMMEDIATE")
        try:
            for stmt in [s.strip() for s in sql.split(";") if s.strip()]:
                await conn.execute(stmt)
            await conn.execute(f"PRAGMA user_version={i}")
            await conn.execute("COMMIT")
        except Exception:
            await conn.execute("ROLLBACK")
            raise
    return len(MIGRATIONS)


class _TaskLock:
    """Re-entrant (per asyncio task) lock serializing every write on the shared connection.

    All workers, bots and the API share one aiosqlite connection. Without this, a
    coroutine's `BEGIN IMMEDIATE` fails while another coroutine's transaction is
    open, and plain writes silently join (and can be rolled back with) someone
    else's transaction.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task | None = None
        self._depth = 0

    @property
    def held_by_me(self) -> bool:
        return self._owner is not None and self._owner is asyncio.current_task()

    @asynccontextmanager
    async def hold(self) -> AsyncIterator[None]:
        if self.held_by_me:
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        async with self._lock:
            self._owner, self._depth = asyncio.current_task(), 1
            try:
                yield
            finally:
                self._owner, self._depth = None, 0


class Repo:
    def __init__(self, conn: aiosqlite.Connection):
        self.conn = conn
        self._wlock = _TaskLock()
        self._in_tx = False

    @asynccontextmanager
    async def tx(self) -> AsyncIterator[aiosqlite.Connection]:
        """One serialized transaction. Nested use in the same task joins the outer transaction."""
        async with self._wlock.hold():
            if self._in_tx:
                yield self.conn
                return
            await self.conn.execute("BEGIN IMMEDIATE")
            self._in_tx = True
            try:
                yield self.conn
            except BaseException:
                self._in_tx = False
                await self.conn.execute("ROLLBACK")
                raise
            else:
                self._in_tx = False
                await self.conn.execute("COMMIT")

    async def _write(self, sql: str, params: Any = ()) -> aiosqlite.Cursor:
        """A single serialized write statement (autocommit unless inside our own tx)."""
        async with self._wlock.hold():
            return await self.conn.execute(sql, params)

    # -- audit -----------------------------------------------------------------
    async def _audit(self, actor: str, action: str, request_id: int | None, detail: Any = None) -> None:
        await self.conn.execute(
            "INSERT INTO audit(at, actor, action, request_id, detail) VALUES (?,?,?,?,?)",
            (time.time(), actor, action, request_id, json.dumps(detail) if detail is not None else None),
        )

    async def audit(self, actor: str, action: str, request_id: int | None = None, detail: Any = None) -> None:
        async with self.tx():
            await self._audit(actor, action, request_id, detail)

    # -- requests ----------------------------------------------------------------
    async def get(self, request_id: int) -> RequestRow | None:
        cur = await self.conn.execute("SELECT * FROM requests WHERE id=?", (request_id,))
        row = await cur.fetchone()
        return RequestRow(dict(row)) if row else None

    async def get_by_public_id(self, public_id: str) -> RequestRow | None:
        cur = await self.conn.execute("SELECT * FROM requests WHERE public_id=?", (public_id.upper(),))
        row = await cur.fetchone()
        return RequestRow(dict(row)) if row else None

    async def list_by_state(self, states: tuple[str, ...] | list[str]) -> list[RequestRow]:
        q = f"SELECT * FROM requests WHERE state IN ({','.join('?' * len(states))}) ORDER BY id"
        cur = await self.conn.execute(q, tuple(states))
        return [RequestRow(dict(r)) for r in await cur.fetchall()]

    async def list_active_for(self, source: RequestSource, requester_id: str) -> list[RequestRow]:
        q = (
            f"SELECT * FROM requests WHERE source=? AND requester_id=? "
            f"AND state IN ({','.join('?' * len(ACTIVE_STATES))}) ORDER BY id"
        )
        cur = await self.conn.execute(q, (source.value, requester_id, *ACTIVE_STATES))
        return [RequestRow(dict(r)) for r in await cur.fetchall()]

    async def find_active_duplicate(
        self, media_type: MediaType, title: str, year: int | None, season: int | None,
        tmdb_id: int | None = None, tvdb_id: int | None = None, episode: int | None = None,
    ) -> RequestRow | None:
        """Duplicate = same identity (ids when known, else normalized title+year), same season and same episode.

        A whole-season request (episode NULL) and a single-episode request of that season are different requests.
        """
        params: list[Any] = [media_type.value, *ACTIVE_STATES]
        ident = "lower(title)=lower(?) AND (year IS ? OR year=?)"
        id_params: list[Any] = [title.strip(), year, year]
        if tmdb_id:
            ident = f"(tmdb_id=? OR ({ident}))"
            id_params = [tmdb_id, *id_params]
        elif tvdb_id:
            ident = f"(tvdb_id=? OR ({ident}))"
            id_params = [tvdb_id, *id_params]
        q = (
            f"SELECT * FROM requests WHERE media_type=? AND state IN ({','.join('?' * len(ACTIVE_STATES))}) "
            f"AND {ident} AND (season IS ? OR season=?) AND (episode IS ? OR episode=?) LIMIT 1"
        )
        cur = await self.conn.execute(q, (*params, *id_params, season, season, episode, episode))
        row = await cur.fetchone()
        return RequestRow(dict(row)) if row else None

    async def create(
        self, *, source: RequestSource, idempotency_key: str, requester_id: str, requester_name: str,
        media_type: MediaType, title: str, year: int | None, season: int | None, episode: int | None = None,
    ) -> RequestRow:
        """Idempotent: the same idempotency_key returns the existing row."""
        now = time.time()
        async with self.tx():
            cur = await self.conn.execute("SELECT * FROM requests WHERE idempotency_key=?", (idempotency_key,))
            existing = await cur.fetchone()
            if existing:
                return RequestRow(dict(existing))
            dup = await self.find_active_duplicate(media_type, title, year, season, episode=episode)
            if dup:
                raise DuplicateRequest(dup)
            cur = await self.conn.execute(
                "INSERT INTO requests(public_id, idempotency_key, source, requester_id, requester_name, media_type,"
                " title, year, season, episode, state, created_at, updated_at) VALUES ('',?,?,?,?,?,?,?,?,?,?,?,?)",
                (idempotency_key, source.value, requester_id, requester_name, media_type.value, title.strip(),
                 year, season, episode, RequestState.RESOLVING.value, now, now),
            )
            rid = cur.lastrowid
            await self.conn.execute("UPDATE requests SET public_id=? WHERE id=?", (f"R{rid}", rid))
            await self._audit(f"{source.value}:{requester_id}", "request.create", rid,
                              {"title": title, "year": year, "season": season, "episode": episode,
                               "media_type": media_type.value})
        row = await self.get(rid)
        assert row
        return row

    _UPDATABLE = frozenset({
        "tmdb_id", "tvdb_id", "imdb_id", "arr_id", "canonical_title", "download_id", "release_guid",
        "release_title", "release_indexer_id", "progress", "eta_seconds", "last_progress_at", "error_code",
        "error_message", "retries", "discord_channel_id", "discord_message_id", "discord_last_edit_at",
        "telegram_message_id", "seerr_request_id", "subtitle_status", "year",
    })

    async def update_fields(self, request_id: int, **fields: Any) -> None:
        bad = set(fields) - self._UPDATABLE
        if bad:
            raise ValueError(f"not updatable via update_fields: {bad}")
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        await self._write(
            f"UPDATE requests SET {cols}, updated_at=? WHERE id=?", (*fields.values(), time.time(), request_id)
        )

    async def transition(
        self, request_id: int, target: RequestState, *, actor: str, expect: RequestState | None = None,
        detail: Any = None, **fields: Any,
    ) -> RequestRow:
        """Atomically move a request to `target`, optionally guarding on the current state.

        `expect` makes the transition a compare-and-set, so two workers (or a
        replayed callback) cannot both advance the same request.
        """
        async with self.tx():
            cur = await self.conn.execute("SELECT state FROM requests WHERE id=?", (request_id,))
            row = await cur.fetchone()
            if row is None:
                raise KeyError(request_id)
            current = RequestState(row["state"])
            if expect is not None and current is not expect:
                raise StaleState(current, expect)
            check_transition(current, target)
            if fields:
                await self.update_fields(request_id, **fields)
            await self.conn.execute(
                "UPDATE requests SET state=?, updated_at=? WHERE id=?", (target.value, time.time(), request_id)
            )
            await self._audit(actor, f"state:{current.value}->{target.value}", request_id, detail)
        row2 = await self.get(request_id)
        assert row2
        return row2

    # -- approvals ---------------------------------------------------------------
    async def create_approval(
        self, request_id: int, kind: ApprovalKind, payload: dict, payload_hash: str, *, proposed_by: str,
        ttl_s: int, supersede: bool = True,
    ) -> str:
        """Create a pending approval.

        By default supersedes any pending approval of the same kind for the request.
        Pass supersede=False to create sibling options (e.g. several identity or
        exception choices offered at once); the caller must supersede the old set
        first and the pipeline supersedes the siblings once one is acted on.
        """
        token = uuid.uuid4().hex[:16]
        now = time.time()
        async with self.tx():
            if supersede:
                await self.conn.execute(
                    "UPDATE approvals SET status=? WHERE request_id=? AND kind=? AND status=?",
                    (ApprovalStatus.SUPERSEDED.value, request_id, kind.value, ApprovalStatus.PENDING.value),
                )
            await self.conn.execute(
                "INSERT INTO approvals(token, request_id, kind, status, payload_hash, payload, proposed_by,"
                " expires_at, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (token, request_id, kind.value, ApprovalStatus.PENDING.value, payload_hash, json.dumps(payload),
                 proposed_by, now + ttl_s, now),
            )
            await self._audit(proposed_by, f"approval.create:{kind.value}", request_id, {"token": token})
        return token

    async def get_approval(self, token: str) -> dict | None:
        cur = await self.conn.execute("SELECT * FROM approvals WHERE token=?", (token,))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def decide_approval(self, token: str, decision: ApprovalStatus, *, decided_by: str) -> dict:
        """Single-use compare-and-set: only a PENDING, unexpired approval can be decided."""
        assert decision in (ApprovalStatus.APPROVED, ApprovalStatus.REJECTED)
        now = time.time()
        async with self.tx():
            cur = await self.conn.execute(
                "UPDATE approvals SET status=?, decided_by=?, decided_at=? "
                "WHERE token=? AND status=? AND expires_at>?",
                (decision.value, decided_by, now, token, ApprovalStatus.PENDING.value, now),
            )
            if cur.rowcount != 1:
                existing = await (await self.conn.execute("SELECT * FROM approvals WHERE token=?", (token,))).fetchone()
                raise ApprovalNotPending(dict(existing) if existing else None)
            row = dict(await (await self.conn.execute("SELECT * FROM approvals WHERE token=?", (token,))).fetchone())
            await self._audit(decided_by, f"approval.{decision.value}:{row['kind']}", row["request_id"],
                              {"token": token, "payload_hash": row["payload_hash"]})
        return row

    async def supersede_pending(self, request_id: int, kind: ApprovalKind | None = None) -> None:
        q = "UPDATE approvals SET status=? WHERE request_id=? AND status=?"
        params: list[Any] = [ApprovalStatus.SUPERSEDED.value, request_id, ApprovalStatus.PENDING.value]
        if kind:
            q += " AND kind=?"
            params.append(kind.value)
        await self._write(q, params)

    async def list_approved_unconsumed(self, kinds: tuple[ApprovalKind, ...]) -> list[dict]:
        """Approved approvals of `kinds` that no worker has acted on yet.

        Workers mark an approval as acted on with `mark_consumed(token)`; this keeps
        owner decisions durable across restarts (at-least-once, workers re-check state).
        """
        q = (
            "SELECT a.* FROM approvals a LEFT JOIN kv ON kv.k = 'consumed:' || a.token "
            f"WHERE a.status=? AND a.kind IN ({','.join('?' * len(kinds))}) AND kv.k IS NULL "
            "ORDER BY a.decided_at, a.id"
        )
        cur = await self.conn.execute(q, (ApprovalStatus.APPROVED.value, *(k.value for k in kinds)))
        return [dict(r) for r in await cur.fetchall()]

    async def mark_consumed(self, token: str) -> None:
        await self.kv_set(f"consumed:{token}", "1")

    async def expire_approvals(self, now: float | None = None) -> list[dict]:
        """Mark PENDING approvals past their TTL as EXPIRED; returns the rows that expired."""
        now = time.time() if now is None else now
        async with self.tx():
            cur = await self.conn.execute(
                "SELECT * FROM approvals WHERE status=? AND expires_at<=?", (ApprovalStatus.PENDING.value, now))
            rows = [dict(r) for r in await cur.fetchall()]
            if rows:
                await self.conn.execute(
                    f"UPDATE approvals SET status=? WHERE id IN ({','.join('?' * len(rows))})",
                    (ApprovalStatus.EXPIRED.value, *(r["id"] for r in rows)))
                for r in rows:
                    await self._audit("system", f"approval.expired:{r['kind']}", r["request_id"], {"token": r["token"]})
        return rows

    async def prune(self, older_than_s: float = 90 * 86400) -> dict[str, int]:
        """Retention: drop old audit rows, settled events, delivered/abandoned outbox rows and consumed markers.

        Requests and approvals are never pruned (they are the record of what was acquired and who approved it).
        """
        cutoff = time.time() - older_than_s
        out: dict[str, int] = {}
        async with self.tx():
            for name, sql, params in (
                ("audit", "DELETE FROM audit WHERE at<?", (cutoff,)),
                ("events", "DELETE FROM events WHERE created_at<? AND delivery IN (?,?,?,?)",
                 (cutoff, EventDelivery.ANSWERED.value, EventDelivery.DROPPED.value,
                  EventDelivery.FAILED.value, EventDelivery.FALLBACK_SENT.value)),
                ("outbox", "DELETE FROM outbox WHERE created_at<? AND (sent_at IS NOT NULL OR attempts>=8)",
                 (cutoff,)),
                ("kv", ("DELETE FROM kv WHERE k LIKE 'consumed:%' AND substr(k, 10) IN "
                        "(SELECT token FROM approvals WHERE created_at<?)"), (cutoff,)),
            ):
                cur = await self.conn.execute(sql, params)
                out[name] = cur.rowcount
        return out

    async def pending_approvals(self) -> list[dict]:
        cur = await self.conn.execute(
            "SELECT * FROM approvals WHERE status=? AND expires_at>? ORDER BY id",
            (ApprovalStatus.PENDING.value, time.time()),
        )
        return [dict(r) for r in await cur.fetchall()]

    # -- events ------------------------------------------------------------------
    async def enqueue_event(
        self, *, code: EventCode, severity: Severity, request_id: int | None, state: str | None,
        payload: dict, fingerprint: str, cooldown_s: int,
    ) -> str | None:
        """Insert unless an event with the same fingerprint exists within the cooldown."""
        now = time.time()
        async with self.tx():
            cur = await self.conn.execute(
                "SELECT event_id FROM events WHERE fingerprint=? AND created_at>? LIMIT 1",
                (fingerprint, now - cooldown_s),
            )
            if await cur.fetchone():
                return None
            event_id = f"E{uuid.uuid4().hex[:12]}"
            await self.conn.execute(
                "INSERT INTO events(event_id, fingerprint, code, severity, request_id, state_at_emit, payload,"
                " delivery, next_attempt_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (event_id, fingerprint, code.value, severity.value, request_id, state, json.dumps(payload),
                 EventDelivery.QUEUED.value, now, now, now),
            )
        return event_id

    async def due_events(self, limit: int = 10) -> list[dict]:
        cur = await self.conn.execute(
            "SELECT * FROM events WHERE delivery=? AND next_attempt_at<=? ORDER BY id LIMIT ?",
            (EventDelivery.QUEUED.value, time.time(), limit),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def set_event_delivery(self, event_id: str, delivery: EventDelivery, *, retry_in_s: float | None = None,
                                 response: dict | None = None) -> None:
        now = time.time()
        await self._write(
            "UPDATE events SET delivery=?, attempts=attempts+1, next_attempt_at=?, response=COALESCE(?, response),"
            " updated_at=? WHERE event_id=?",
            (delivery.value, now + (retry_in_s or 0), json.dumps(response) if response else None, now, event_id),
        )

    async def mark_event_answered(self, event_id: str, response: dict) -> bool:
        """Compare-and-set: only the first valid response for an event is stored."""
        async with self.tx():
            cur = await self.conn.execute(
                "UPDATE events SET delivery=?, response=?, updated_at=? WHERE event_id=? AND delivery!=?",
                (EventDelivery.ANSWERED.value, json.dumps(response), time.time(), event_id,
                 EventDelivery.ANSWERED.value),
            )
            return cur.rowcount == 1

    async def due_events_in(self, deliveries: tuple[EventDelivery, ...], limit: int = 10) -> list[dict]:
        cur = await self.conn.execute(
            f"SELECT * FROM events WHERE delivery IN ({','.join('?' * len(deliveries))}) AND next_attempt_at<=?"
            " ORDER BY id LIMIT ?",
            (*(d.value for d in deliveries), time.time(), limit),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def get_event(self, event_id: str) -> dict | None:
        cur = await self.conn.execute("SELECT * FROM events WHERE event_id=?", (event_id,))
        row = await cur.fetchone()
        return dict(row) if row else None

    # -- outbox ------------------------------------------------------------------
    async def enqueue_notification(self, channel: str, dedupe_key: str, payload: dict,
                                   request_id: int | None = None) -> bool:
        cur = await self._write(
            "INSERT OR IGNORE INTO outbox(channel, dedupe_key, request_id, payload, next_attempt_at, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (channel, dedupe_key, request_id, json.dumps(payload), time.time(), time.time()),
        )
        return cur.rowcount == 1

    async def due_notifications(self, limit: int = 20, channels: tuple[str, ...] | list[str] | None = None) -> list[dict]:
        q = "SELECT * FROM outbox WHERE sent_at IS NULL AND next_attempt_at<=? AND attempts<8"
        params: list[Any] = [time.time()]
        if channels:
            q += f" AND channel IN ({','.join('?' * len(channels))})"
            params.extend(channels)
        cur = await self.conn.execute(q + " ORDER BY id LIMIT ?", (*params, limit))
        return [dict(r) for r in await cur.fetchall()]

    async def mark_notification(self, notif_id: int, *, sent: bool) -> None:
        if sent:
            await self._write("UPDATE outbox SET sent_at=?, attempts=attempts+1 WHERE id=?",
                                    (time.time(), notif_id))
        else:  # exponential backoff, capped at 30 min
            await self._write(
                "UPDATE outbox SET attempts=attempts+1,"
                " next_attempt_at=? + MIN(1800, 15 * (1 << attempts)) WHERE id=?",
                (time.time(), notif_id),
            )

    # -- kv ----------------------------------------------------------------------
    async def kv_get(self, k: str) -> str | None:
        cur = await self.conn.execute("SELECT v FROM kv WHERE k=?", (k,))
        row = await cur.fetchone()
        return row["v"] if row else None

    async def kv_set(self, k: str, v: str) -> None:
        await self._write("INSERT INTO kv(k, v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))


class StaleState(Exception):
    def __init__(self, current: RequestState, expected: RequestState):
        super().__init__(f"request is {current.value}, expected {expected.value}")
        self.current = current
        self.expected = expected


class ApprovalNotPending(Exception):
    def __init__(self, approval: dict | None):
        super().__init__("approval is not pending (already decided, superseded, expired or unknown)")
        self.approval = approval
