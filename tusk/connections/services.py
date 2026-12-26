"""Opening target-server connections for a saved profile."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import psycopg
from django.conf import settings

from tusk.core.pg import network
from tusk.core.pg.editor import sessions
from tusk.core.pg.pool import PoolKey, pools, vault
from tusk.core.pg.session import SessionOptions, connect, server_info
from tusk.core.pg.tunnel import HostKeyUntrusted, TunnelError, temporary, tunnels

from .models import ConnectionProfile


class PasswordRequired(Exception):
    """The profile asks for its password each time and none is in memory."""


def session_options(profile: ConnectionProfile) -> SessionOptions:
    return SessionOptions(
        read_only=profile.read_only, statement_timeout_ms=settings.TUSK_STATEMENT_TIMEOUT_MS
    )


def password_for(profile: ConnectionProfile) -> str | None:
    """The password to connect with, or raise PasswordRequired."""
    if not profile.ask_password:
        return None  # use the stored one, which may be empty
    password = vault.get(profile.user_id, profile.pk)
    if password is None:
        raise PasswordRequired
    return password


async def conninfo(profile: ConnectionProfile, dbname: str) -> str:
    """How to connect to ``dbname``, with the profile's SSH tunnel open.

    Raises PasswordRequired, HostKeyUntrusted, TunnelError or NetworkRefused.
    """
    password = password_for(profile)
    if profile.use_ssh:
        port = await tunnels.open(profile.user_id, profile.pk, profile.tunnel_spec())
        return profile.conninfo(password=password, dbname=dbname, tunnel_port=port)
    route = await network.route(profile.host)
    return profile.conninfo(password=password, dbname=dbname, route=route)


async def disconnect(profile: ConnectionProfile) -> None:
    """Close everything its user has open for a profile, and forget the
    password they typed."""
    await close(profile.user_id, profile.pk)


async def close(user_id: int | None, profile_id: int) -> None:
    """The same for any user, or for everybody if ``user_id`` is None. Open
    transactions are rolled back and running queries cancelled."""
    vault.forget(user_id, profile_id)
    await sessions.close_where(user_id, profile_id)
    await pools.close_profile(user_id, profile_id)
    await tunnels.close_where(user_id, profile_id)


async def close_user(user_id: int) -> None:
    """Close everything a user has open, on every connection."""
    vault.forget(user_id)
    await sessions.close_where(user_id)
    await pools.close_user(user_id)
    await tunnels.close_where(user_id)


def is_open(profile: ConnectionProfile, dbname: str) -> bool:
    """Whether the profile's user already has a pool for this database."""
    return pools.has(profile.user_id, profile.pk, dbname)


@asynccontextmanager
async def connection(
    profile: ConnectionProfile, dbname: str | None = None
) -> AsyncIterator[psycopg.AsyncConnection]:
    """A pooled, auto-commit connection to ``dbname`` (default: the profile's)."""
    dbname = dbname or profile.database
    key = PoolKey(profile.user_id, profile.pk, profile.version, dbname)
    info = await conninfo(profile, dbname)
    async with pools.connection(key, info, session_options(profile)) as conn:
        yield conn


@dataclass(frozen=True)
class TestResult:
    ok: bool
    message: str
    version: str = ""
    read_only: bool = False
    # Set when the SSH server's key must be confirmed first.
    untrusted: HostKeyUntrusted | None = None


async def test_connection(profile: ConnectionProfile, password: str | None = None) -> TestResult:
    """Connect once, outside any pool, and report what happened."""
    options = SessionOptions(
        read_only=profile.read_only,
        statement_timeout_ms=settings.TUSK_STATEMENT_TIMEOUT_MS,
        connect_timeout=10,
    )
    try:
        if profile.use_ssh:
            async with temporary(profile.tunnel_spec()) as port:
                info = await _check(profile.conninfo(password=password, tunnel_port=port), options)
        else:
            route = await network.route(profile.host)
            info = await _check(profile.conninfo(password=password, route=route), options)
    except HostKeyUntrusted as exc:
        return TestResult(ok=False, message=str(exc), untrusted=exc)
    except (TunnelError, network.NetworkRefused) as exc:
        return TestResult(ok=False, message=str(exc))
    except psycopg.Error as exc:
        return TestResult(ok=False, message=error_message(exc))
    version = info.version.split(" on ")[0].split(",")[0]
    return TestResult(ok=True, message="Connected.", version=version, read_only=info.read_only)


async def _check(info: str, options: SessionOptions):
    async with await connect(info, options) as conn:
        return await server_info(conn)


def error_message(exc: Exception) -> str:
    """A user-facing message for a psycopg error.

    Postgres messages can quote values the user typed (say, an invalid
    filter), which is fine to show them, but never goes to the logs.
    """
    diag = getattr(exc, "diag", None)
    primary = getattr(diag, "message_primary", None) if diag else None
    text = primary or str(exc).strip() or exc.__class__.__name__
    # libpq connection errors repeat themselves per address tried; keep the gist.
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[0] if lines else text
