"""Connection pools for target servers, kept in process memory.

Tusk runs as one process with one event loop (see CLAUDE.md), so a module
level :data:`pools` manager is shared by every request. Each pool is keyed by
:class:`PoolKey`: the user it's for (never shared, even on a connection several
people use), the connection profile, a version string that
changes whenever the profile is saved, and the database name. Editing a
profile therefore starts a fresh pool; the old one is closed by the next sweep.

Pools are small (``max_size`` 4), open connections lazily and close idle ones
after ``IDLE_SECONDS``. A pool nobody has used for ``IDLE_SECONDS`` is closed
and dropped on the next :meth:`PoolManager.get`, together with any password
the user typed for an "ask every time" profile (see :class:`PasswordVault`).

Nothing here logs conninfo strings, which can hold passwords.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import psycopg
from psycopg_pool import AsyncConnectionPool

from .session import SessionOptions, build_conninfo, connect

logger = logging.getLogger(__name__)

IDLE_SECONDS = 600
MAX_POOL_SIZE = 4
MAX_POOLS = 32
POOL_TIMEOUT = 15


@dataclass(frozen=True)
class PoolKey:
    user_id: int
    profile_id: int
    version: str
    dbname: str


@dataclass
class _Entry:
    pool: AsyncConnectionPool
    loop: asyncio.AbstractEventLoop
    last_used: float = field(default_factory=time.monotonic)


class PoolManager:
    def __init__(self, *, idle_seconds: int = IDLE_SECONDS, max_pools: int = MAX_POOLS):
        self.idle_seconds = idle_seconds
        self.max_pools = max_pools  # per user, so nobody can push out someone else's
        self._entries: dict[PoolKey, _Entry] = {}
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    async def get(
        self, key: PoolKey, conninfo: str, options: SessionOptions
    ) -> AsyncConnectionPool:
        """Return the open pool for ``key``, creating it if needed.

        ``conninfo`` and ``options`` are only used when a new pool is made.
        """
        loop = asyncio.get_running_loop()
        async with self._get_lock():
            await self._sweep(loop)
            entry = self._entries.get(key)
            if entry is not None and entry.loop is not loop:
                # A pool belongs to the event loop that opened it. Production
                # has one loop; this only happens in tests and dev reloads.
                del self._entries[key]
                entry = None
            if entry is None:
                # Connect once directly first. A pool retries failed
                # connections in the background and the caller would only
                # see a timeout; this surfaces the real error (bad password,
                # unknown host) straight away.
                probe = await connect(conninfo, options)
                await probe.close()
                await self._evict_for_room(key.user_id, loop)
                pool = AsyncConnectionPool(
                    build_conninfo(conninfo, options),
                    min_size=0,
                    max_size=MAX_POOL_SIZE,
                    max_idle=self.idle_seconds,
                    timeout=POOL_TIMEOUT,
                    reconnect_timeout=POOL_TIMEOUT,
                    kwargs={"autocommit": True},
                    open=False,
                    name=f"tusk-{key.profile_id}",
                )
                await pool.open(wait=False)
                entry = _Entry(pool=pool, loop=loop)
                self._entries[key] = entry
            entry.last_used = time.monotonic()
            return entry.pool

    @asynccontextmanager
    async def connection(
        self, key: PoolKey, conninfo: str, options: SessionOptions
    ) -> AsyncIterator[psycopg.AsyncConnection]:
        pool = await self.get(key, conninfo, options)
        async with pool.connection() as conn:
            yield conn

    async def close_profile(self, user_id: int | None, profile_id: int) -> None:
        """Close one user's pools for a profile (all versions and databases),
        or everybody's if ``user_id`` is None."""
        async with self._get_lock():
            doomed = [
                k
                for k in self._entries
                if k.profile_id == profile_id and user_id in (None, k.user_id)
            ]
            await self._close_keys(doomed, asyncio.get_running_loop())

    async def close_user(self, user_id: int) -> None:
        async with self._get_lock():
            doomed = [k for k in self._entries if k.user_id == user_id]
            await self._close_keys(doomed, asyncio.get_running_loop())

    async def close_all(self) -> None:
        async with self._get_lock():
            await self._close_keys(list(self._entries), asyncio.get_running_loop())

    def keys(self) -> list[PoolKey]:
        return list(self._entries)

    def has(self, user_id: int, profile_id: int, dbname: str) -> bool:
        return any(
            (key.user_id, key.profile_id, key.dbname) == (user_id, profile_id, dbname)
            for key in self._entries
        )

    async def _sweep(self, loop) -> None:
        cutoff = time.monotonic() - self.idle_seconds
        stale = [k for k, e in self._entries.items() if e.last_used < cutoff]
        await self._close_keys(stale, loop)

    async def _evict_for_room(self, user_id: int, loop) -> None:
        while len(mine := [k for k in self._entries if k.user_id == user_id]) >= self.max_pools:
            oldest = min(mine, key=lambda k: self._entries[k].last_used)
            await self._close_keys([oldest], loop)

    async def _close_keys(self, keys, loop) -> None:
        for key in keys:
            entry = self._entries.pop(key, None)
            if entry is None or entry.loop is not loop:
                continue
            try:
                await entry.pool.close(timeout=1)
            except Exception:  # pragma: no cover - best effort
                logger.warning("Could not close a connection pool cleanly.")


class PasswordVault:
    """Passwords typed for "ask every time" profiles, kept only in memory.

    Entries expire after ``idle_seconds`` without use, on sign-out, and when
    the process restarts. They are never written to disk or the database.
    """

    def __init__(self, *, idle_seconds: int = IDLE_SECONDS):
        self.idle_seconds = idle_seconds
        self._items: dict[tuple[int, int], tuple[str, float]] = {}

    def put(self, user_id: int, profile_id: int, password: str) -> None:
        self._items[(user_id, profile_id)] = (password, time.monotonic())

    def get(self, user_id: int, profile_id: int) -> str | None:
        item = self._items.get((user_id, profile_id))
        if item is None:
            return None
        password, stamp = item
        now = time.monotonic()
        if now - stamp > self.idle_seconds:
            del self._items[(user_id, profile_id)]
            return None
        self._items[(user_id, profile_id)] = (password, now)
        return password

    def forget(self, user_id: int | None, profile_id: int | None = None) -> None:
        """Forget what one user typed, or everybody if ``user_id`` is None."""
        for key in list(self._items):
            if user_id in (None, key[0]) and profile_id in (None, key[1]):
                del self._items[key]

    def clear(self) -> None:
        self._items.clear()


pools = PoolManager()
vault = PasswordVault()
