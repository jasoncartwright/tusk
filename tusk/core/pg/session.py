"""Opening connections to target servers with Tusk's session guarantees.

Every connection Tusk opens sets, at session start:

* ``application_name`` so DBAs can see Tusk in ``pg_stat_activity``;
* ``statement_timeout`` (60 s by default) so no query runs forever;
* ``default_transaction_read_only = on`` for read-only connection profiles,
  so writes are refused by Postgres itself, not just hidden in the UI.

The settings travel in the libpq ``options`` startup parameter, so they are in
force before the first statement runs. A statement such as ``SET
default_transaction_read_only = off`` can still change them later in the
session; the query editor guards against that on read-only profiles (see
``runner.py``).
"""

from __future__ import annotations

from dataclasses import dataclass

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo

APPLICATION_NAME = "tusk"
DEFAULT_CONNECT_TIMEOUT = 10


@dataclass(frozen=True)
class SessionOptions:
    read_only: bool = False
    statement_timeout_ms: int = 60_000
    application_name: str = APPLICATION_NAME
    connect_timeout: int = DEFAULT_CONNECT_TIMEOUT
    # 0 leaves the server default. The query editor sets it so an abandoned
    # transaction is rolled back by Postgres itself.
    idle_in_transaction_timeout_ms: int = 0

    def startup_options(self) -> str:
        """The libpq ``options`` value carrying the session settings."""
        if self.statement_timeout_ms < 0:
            raise ValueError("statement_timeout_ms must not be negative")
        settings = [f"-c statement_timeout={int(self.statement_timeout_ms)}"]
        if self.read_only:
            settings.append("-c default_transaction_read_only=on")
        if self.idle_in_transaction_timeout_ms > 0:
            settings.append(
                f"-c idle_in_transaction_session_timeout={int(self.idle_in_transaction_timeout_ms)}"
            )
        return " ".join(settings)


@dataclass(frozen=True)
class ServerInfo:
    version_num: int
    version: str
    read_only: bool
    statement_timeout: str

    @property
    def major(self) -> int:
        return self.version_num // 10_000


def build_conninfo(conninfo: str, options: SessionOptions) -> str:
    """Merge Tusk's session settings into a user-supplied conninfo or URL.

    Any ``options`` the user already set (say ``-c search_path=app``) are
    kept; Tusk's settings come after them, and the last ``-c`` wins, so a
    user can't switch off read-only or the timeout this way.
    """
    existing = conninfo_to_dict(conninfo).get("options", "")
    return make_conninfo(
        conninfo,
        application_name=options.application_name,
        connect_timeout=options.connect_timeout,
        options=f"{existing} {options.startup_options()}".strip(),
    )


async def connect(conninfo: str, options: SessionOptions | None = None) -> psycopg.AsyncConnection:
    """Open an auto-commit async connection with Tusk's session settings."""
    options = options or SessionOptions()
    return await psycopg.AsyncConnection.connect(build_conninfo(conninfo, options), autocommit=True)


async def server_info(conn: psycopg.AsyncConnection) -> ServerInfo:
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT current_setting('server_version_num')::int, version(),"
            " current_setting('default_transaction_read_only') = 'on',"
            " current_setting('statement_timeout')"
        )
        version_num, version, read_only, timeout = await cur.fetchone()
    return ServerInfo(
        version_num=version_num, version=version, read_only=read_only, statement_timeout=timeout
    )
