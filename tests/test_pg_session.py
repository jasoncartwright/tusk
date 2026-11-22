"""Session guarantees against every supported Postgres major version."""

import psycopg
import pytest
from psycopg import sql

from tusk.core.pg.session import SessionOptions, build_conninfo, connect, server_info

pytestmark = pytest.mark.pg

HOSTILE_NAMES = [
    'weird "quoted" name',
    "semi;colon; DROP TABLE x; --",
    "ünïcødé 表",
    "Mixed Case",
    "back\\slash",
]


def test_build_conninfo_merges_settings():
    conninfo = build_conninfo(
        "postgresql://u@db.example/app?sslmode=require",
        SessionOptions(read_only=True, statement_timeout_ms=1500),
    )
    assert "sslmode=require" in conninfo
    assert "application_name=tusk" in conninfo
    assert "statement_timeout=1500" in conninfo
    assert "default_transaction_read_only=on" in conninfo


def test_negative_timeout_is_refused():
    with pytest.raises(ValueError):
        SessionOptions(statement_timeout_ms=-1).startup_options()


async def test_server_version_and_defaults(target_pg):
    major, url = target_pg
    async with await connect(url) as conn:
        info = await server_info(conn)
        assert info.major == major
        assert not info.read_only
        assert info.statement_timeout == "1min"
        async with conn.cursor() as cur:
            await cur.execute("SELECT current_setting('application_name')")
            assert (await cur.fetchone())[0] == "tusk"


async def test_read_only_profile_is_enforced_by_postgres(target_pg):
    _, url = target_pg
    async with await connect(url, SessionOptions(read_only=True)) as conn:
        assert (await server_info(conn)).read_only
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            await conn.execute("CREATE TABLE tusk_should_not_exist (id int)")


async def test_statement_timeout_cancels_long_queries(target_pg):
    _, url = target_pg
    async with await connect(url, SessionOptions(statement_timeout_ms=200)) as conn:
        with pytest.raises(psycopg.errors.QueryCanceled):
            await conn.execute("SELECT pg_sleep(5)")


@pytest.mark.parametrize("name", HOSTILE_NAMES)
async def test_hostile_identifiers_round_trip(target_pg, name):
    """App-built SQL uses psycopg.sql composition only; prove it survives
    identifiers that would break string formatting."""
    _, url = target_pg
    async with await connect(url) as conn:
        table = sql.Identifier(name)
        await conn.execute(
            sql.SQL("CREATE TEMP TABLE {} ({} text)").format(table, sql.Identifier(name))
        )
        await conn.execute(sql.SQL("INSERT INTO {} VALUES ({})").format(table, sql.Literal(name)))
        async with conn.cursor() as cur:
            await cur.execute(
                sql.SQL("SELECT {col} FROM {tbl} WHERE {col} = %s").format(
                    col=sql.Identifier(name), tbl=table
                ),
                [name],
            )
            assert (await cur.fetchone())[0] == name
            await cur.execute(
                "SELECT relname FROM pg_class WHERE relname = %s AND relpersistence = 't'",
                [name],
            )
            assert (await cur.fetchone())[0] == name


def test_user_options_are_kept_but_cannot_override_tusk():
    from psycopg.conninfo import conninfo_to_dict

    conninfo = build_conninfo(
        "host=db options='-c search_path=app -c default_transaction_read_only=off'",
        SessionOptions(read_only=True),
    )
    options = conninfo_to_dict(conninfo)["options"]
    assert options.startswith("-c search_path=app")
    assert options.rindex("default_transaction_read_only=on") > options.index("=off")


async def test_user_options_survive_on_a_real_server(target_pg):
    _, url = target_pg
    from psycopg.conninfo import make_conninfo

    with_path = make_conninfo(url, options="-c search_path=tusk_test,public")
    async with await connect(with_path, SessionOptions(read_only=True)) as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT current_setting('search_path')")
            assert (await cur.fetchone())[0] == "tusk_test,public"
        assert (await server_info(conn)).read_only
