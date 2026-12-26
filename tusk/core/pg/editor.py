"""Pinned connections for the query editor.

Each editor (one per browser session, connection profile and database) gets
its own connection, kept open between runs, so a ``BEGIN`` in one run is
still open in the next. Sessions live in process memory, like the pools (one
process, one event loop).

An idle session is closed after ``idle_seconds``; if a transaction was open,
closing the connection rolls it back. Postgres backs this up with
``idle_in_transaction_session_timeout`` set a little longer, so an abandoned
transaction can't hold locks even if Tusk never looks at the session again.
When a session that had a transaction open has lost its connection, the next
run is refused with :class:`TransactionLost` instead of quietly running in
auto-commit on a new connection, which would commit statements the user
meant to be inside a transaction.

Nothing here logs conninfo strings or SQL.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field

import psycopg

from .runner import transaction_state
from .session import SessionOptions, build_conninfo

logger = logging.getLogger(__name__)

IDLE_SECONDS = 600
MAX_SESSIONS = 64
# Postgres ends an idle transaction this long after Tusk would have.
SERVER_GRACE_SECONDS = 60


class TransactionLost(Exception):
    """The session's open transaction was rolled back (idle, or the
    connection dropped). Nothing was run."""


class SessionBusy(Exception):
    """A query is already running in this editor."""


@dataclass(frozen=True)
class EditorKey:
    user_id: int
    token: str  # random, kept in the user's Django session


@dataclass
class EditorSession:
    key: EditorKey
    profile_id: int
    version: str
    dbname: str
    loop: asyncio.AbstractEventLoop
    conn: psycopg.AsyncConnection | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_used: float = field(default_factory=time.monotonic)
    # Transaction state at the end of the last run: "idle", "open", "failed".
    state: str = "idle"
    lost: bool = False
    had_connection: bool = False
    cancel_requested: bool = False
    type_names: dict[int, str] = field(default_factory=dict)

    @property
    def running(self) -> bool:
        return self.lock.locked()

    @property
    def in_transaction(self) -> bool:
        return self.state in ("open", "failed")

    def matches(self, profile_id: int, version: str, dbname: str) -> bool:
        return (self.profile_id, self.version, self.dbname) == (profile_id, version, dbname)

    async def connect(self, conninfo: str, options: SessionOptions) -> bool:
        """Make sure the connection is open. Returns True if it is new after
        an earlier one closed (session settings were reset).

        Raises TransactionLost if a transaction was open when the old
        connection went away.
        """
        alive = self.conn is not None and not self.conn.closed and not self.conn.broken
        if alive:
            return False
        if self.lost or self.in_transaction:
            self.lost = False
            self.state = "idle"
            await self._close()
            raise TransactionLost
        reconnected = self.had_connection
        self.conn = await psycopg.AsyncConnection.connect(
            build_conninfo(conninfo, options), autocommit=True, prepare_threshold=None
        )
        self.had_connection = True
        self.type_names.clear()
        return reconnected

    def finish(self) -> None:
        """Record the state after a run."""
        self.last_used = time.monotonic()
        self.cancel_requested = False
        if self.conn is None or self.conn.closed or self.conn.broken:
            self.lost = self.lost or self.in_transaction
            self.state = "idle"
            return
        self.state = transaction_state(self.conn)

    async def cancel(self) -> bool:
        """Cancel the running statement, if any."""
        if not self.running or self.conn is None or self.conn.closed:
            return False
        self.cancel_requested = True
        try:
            await self.conn.cancel_safe(timeout=5)
        except psycopg.Error:
            logger.warning("Could not cancel an editor query.")
            return False
        return True

    async def _close(self) -> None:
        conn, self.conn = self.conn, None
        if conn is not None and not conn.closed:
            try:
                await conn.close()
            except Exception:  # pragma: no cover - best effort
                logger.warning("Could not close an editor connection cleanly.")

    async def expire(self) -> None:
        """Close the connection; an open transaction is rolled back."""
        if self.in_transaction:
            self.lost = True
        self.state = "idle"
        await self._close()


class EditorSessions:
    def __init__(self, *, idle_seconds: int = IDLE_SECONDS, max_sessions: int = MAX_SESSIONS):
        self.idle_seconds = idle_seconds
        self.max_sessions = max_sessions  # per user
        self._items: dict[EditorKey, EditorSession] = {}

    def options(self, base: SessionOptions) -> SessionOptions:
        """Session settings for an editor connection."""
        return SessionOptions(
            read_only=base.read_only,
            statement_timeout_ms=base.statement_timeout_ms,
            application_name=f"{base.application_name} editor",
            connect_timeout=base.connect_timeout,
            idle_in_transaction_timeout_ms=(self.idle_seconds + SERVER_GRACE_SECONDS) * 1000,
        )

    async def get(
        self, key: EditorKey, profile_id: int, version: str, dbname: str
    ) -> EditorSession:
        """The session for ``key``, made fresh if the profile or database
        changed. A session whose profile was edited keeps the "transaction
        lost" warning for its next run."""
        loop = asyncio.get_running_loop()
        await self.sweep()
        session = self._items.get(key)
        if session is not None and (
            session.loop is not loop or not session.matches(profile_id, version, dbname)
        ):
            if session.running:
                raise SessionBusy
            lost = session.in_transaction or session.lost
            if session.loop is loop:
                await session.expire()
            del self._items[key]
            session = None
            if lost:
                fresh = EditorSession(key, profile_id, version, dbname, loop, lost=True)
                self._items[key] = fresh
                session = fresh
        if session is None:
            await self._make_room(key.user_id)
            session = EditorSession(key, profile_id, version, dbname, loop)
            self._items[key] = session
        session.last_used = time.monotonic()
        return session

    def find(self, key: EditorKey) -> EditorSession | None:
        return self._items.get(key)

    async def sweep(self) -> None:
        cutoff = time.monotonic() - self.idle_seconds
        loop = asyncio.get_running_loop()
        for session in list(self._items.values()):
            if session.loop is not loop:
                self._items.pop(session.key, None)
                continue
            if session.conn is not None and not session.running and session.last_used < cutoff:
                await session.expire()

    async def _make_room(self, user_id: int) -> None:
        while (
            len(mine := [s for s in self._items.values() if s.key.user_id == user_id])
            >= self.max_sessions
        ):
            idle = [s for s in mine if not s.running]
            if not idle:
                return
            oldest = min(idle, key=lambda s: s.last_used)
            await oldest.expire()
            del self._items[oldest.key]

    async def close(self, key: EditorKey) -> None:
        """Close one editor's connection; an open transaction is rolled back."""
        session = self._items.pop(key, None)
        if session is None:
            return
        if session.running:
            await session.cancel()
        if session.loop is asyncio.get_running_loop():
            await session._close()

    async def close_where(self, user_id: int | None, profile_id: int | None = None) -> None:
        """Close one user's sessions, or everybody's if ``user_id`` is None."""
        loop = asyncio.get_running_loop()
        for session in list(self._items.values()):
            if user_id is not None and session.key.user_id != user_id:
                continue
            if profile_id is not None and session.profile_id != profile_id:
                continue
            if session.running:
                await session.cancel()
            if session.loop is loop:
                await session._close()
            self._items.pop(session.key, None)

    def drop_user_soon(self, user_id: int) -> None:
        """Close a user's sessions from synchronous code (sign-out)."""
        for session in list(self._items.values()):
            if session.key.user_id != user_id:
                continue
            del self._items[session.key]
            conn = session.conn
            session.conn = None
            if conn is not None and not conn.closed and not session.loop.is_closed():
                session.loop.call_soon_threadsafe(lambda c=conn: asyncio.ensure_future(c.close()))

    async def close_all(self) -> None:
        for session in list(self._items.values()):
            with contextlib.suppress(RuntimeError):  # another loop (tests)
                await session._close()
        self._items.clear()


sessions = EditorSessions()
