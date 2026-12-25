"""The query editor's runner and pinned sessions, against every Postgres version."""

import asyncio
import json

import psycopg
import pytest
from psycopg import sql

from tusk.core.pg import runner, sqltext
from tusk.core.pg.compose import Ident
from tusk.core.pg.editor import EditorKey, EditorSessions, TransactionLost
from tusk.core.pg.session import SessionOptions, connect

pytestmark = pytest.mark.pg

HOSTILE_TABLE = 'odd "name"; DROP TABLE x; --%s'


@pytest.fixture
async def conn(target_pg):
    _, url = target_pg
    async with await psycopg.AsyncConnection.connect(url, autocommit=True) as admin:
        await admin.execute("DROP SCHEMA IF EXISTS tusk_r CASCADE")
        await admin.execute(
            """
            CREATE SCHEMA tusk_r;
            CREATE TABLE tusk_r.items (id int PRIMARY KEY, name text, doc jsonb);
            INSERT INTO tusk_r.items
              SELECT g, 'item ' || g, jsonb_build_object('n', g) FROM generate_series(1, 1200) g;
            UPDATE tusk_r.items SET name = NULL WHERE id = 2;
            UPDATE tusk_r.items SET name = '' WHERE id = 3;
            CREATE TYPE tusk_r.mood AS ENUM ('happy', 'sad');
            """
        )
        await admin.execute(
            sql.SQL("CREATE TABLE {} (v text)").format(Ident("tusk_r", HOSTILE_TABLE)), []
        )
        c = await connect(url)
        yield c
        await c.close()
        await admin.execute("DROP SCHEMA IF EXISTS tusk_r CASCADE")


def stmts(text):
    return sqltext.split(text)


async def run(conn, text, *, read_only=False, **limits):
    r = runner.Runner(conn, read_only=read_only, limits=runner.Limits(**limits))
    return await r.run(stmts(text))


def values(result):
    return [tuple(c.value for c in row) for row in result.rows]


async def test_select_values_are_text_with_null_and_empty_apart(conn):
    out = await run(conn, "select id, name, doc from tusk_r.items where id <= 3 order by id")
    res = out.results[0]
    assert res.error is None and res.status == "SELECT 3"
    assert [c.name for c in res.columns] == ["id", "name", "doc"]
    assert [c.type_name for c in res.columns] == ["int4", "text", "jsonb"]
    assert res.columns[0].is_numeric
    assert values(res) == [
        ("1", "item 1", '{"n": 1}'),
        ("2", None, '{"n": 2}'),
        ("3", "", '{"n": 3}'),
    ]
    assert out.transaction == "idle"


async def test_booleans_and_type_names_match_the_table_browser(conn):
    out = await run(
        conn, "select true as y, false as n, null::bool as u, 1::int8 as big, array[1] as a"
    )
    res = out.results[0]
    assert values(res) == [("true", "false", None, "1", "{1}")]
    assert [c.display_type for c in res.columns] == [
        "boolean",
        "boolean",
        "boolean",
        "bigint",
        "integer[]",
    ]
    assert res.columns[3].is_numeric and not res.columns[4].is_numeric
    group = res.row_groups[0]
    assert [num for _, num in group.lines[0]] == [False, False, False, True, False]


async def test_user_types_get_names(conn):
    out = await run(conn, "select 'happy'::tusk_r.mood as m, array[1,2] as a")
    assert [c.type_name for c in out.results[0].columns] == ["tusk_r.mood", "int4[]"]


async def test_row_cap_and_more_rows(conn):
    out = await run(conn, "select * from tusk_r.items order by id", max_rows=1000)
    res = out.results[0]
    assert len(res.rows) == 1000 and res.more_rows
    exact = await run(conn, "select * from tusk_r.items where id <= 1000", max_rows=1000)
    assert len(exact.results[0].rows) == 1000 and not exact.results[0].more_rows
    small = await run(conn, "select * from tusk_r.items order by id", max_rows=10)
    assert len(small.results[0].rows) == 10 and small.results[0].more_rows


async def test_character_budget_and_cell_limit(conn):
    out = await run(conn, "select repeat('x', 5000) from generate_series(1, 50)", max_chars=20_000)
    res = out.results[0]
    assert all(len(row[0].value) == runner.CELL_LIMIT and row[0].truncated for row in res.rows)
    assert len(res.rows) < 50 and res.more_rows and out.truncated_by_size


async def test_non_cursor_statements_return_rows_too(conn):
    out = await run(
        conn,
        "create temp table t (a int); insert into t values (1), (2) returning a; show timezone",
    )
    create, insert, show = out.results
    assert create.status == "CREATE TABLE" and not create.has_rows
    assert insert.status == "INSERT 0 2" and values(insert) == [("1",), ("2",)]
    assert show.has_rows and show.columns[0].name.lower() == "timezone"


async def test_percent_signs_and_placeholder_lookalikes(conn):
    out = await run(conn, "select '%s' as a, '100%' as b, '%(x)s' as c")
    assert values(out.results[0]) == [("%s", "100%", "%(x)s")]


async def test_hostile_identifiers_in_user_sql(conn):
    quoted = sql.Identifier("tusk_r", HOSTILE_TABLE).as_string(conn)
    out = await run(conn, f"insert into {quoted} values ('a'); select * from {quoted}")  # noqa: S608
    assert out.error is None
    assert values(out.results[1]) == [("a",)]


async def test_error_stops_the_run_and_points_at_the_text(conn):
    script = "select 1;\nselect nme from tusk_r.items;\nselect 3"
    out = await run(conn, script)
    assert len(out.results) == 2 and out.skipped == 1
    err = out.results[1].error
    assert err.sqlstate == "42703"
    assert script[err.position : err.position + 3] == "nme"
    assert out.failed_result is out.results[1]


async def test_error_position_inside_a_non_cursor_statement(conn):
    script = "insert into tusk_r.items (id, nope) values (1, 2)"
    err = (await run(conn, script)).error
    assert script[err.position : err.position + 4] == "nope"


async def test_multiple_commands_in_one_message_are_refused(conn):
    # If the splitter ever got it wrong, the server would refuse rather than
    # run a hidden extra statement.
    stmt = sqltext.analyse("select 1; select 2")
    out = await runner.Runner(conn, read_only=False).run([stmt])
    assert out.error is not None and "multiple commands" in out.error.message


async def test_begin_survives_across_runs(conn):
    await run(conn, "begin; insert into tusk_r.items values (5000, 'pending')")
    assert runner.transaction_state(conn) == "open"
    out = await run(conn, "select name from tusk_r.items where id = 5000")
    assert values(out.results[0]) == [("pending",)] and out.transaction == "open"
    await run(conn, "rollback")
    out = await run(conn, "select count(*) from tusk_r.items where id = 5000")
    assert values(out.results[0]) == [("0",)] and out.transaction == "idle"


async def test_failed_transaction_state(conn):
    out = await run(conn, "begin; select 1/0")
    assert out.transaction == "failed"
    out = await run(conn, "select 1")
    assert "aborted" in out.error.message
    assert (await run(conn, "rollback")).transaction == "idle"


async def test_auto_commit_without_begin(conn):
    await run(conn, "insert into tusk_r.items values (6000, 'kept'); select 1/0")
    out = await run(conn, "select name from tusk_r.items where id = 6000")
    assert values(out.results[0]) == [("kept",)]


async def test_client_copy_is_refused(conn):
    out = await run(conn, "copy tusk_r.items to stdout")
    assert "COPY" in out.error.message
    assert (await run(conn, "select 1")).error is None


@pytest.mark.parametrize(
    "script",
    [
        "insert into tusk_r.items values (7000, 'x')",
        "set transaction read write; insert into tusk_r.items values (7000, 'x')",
        "set transaction_read_only = off; insert into tusk_r.items values (7000, 'x')",
        "select set_config('transaction_read_only', 'off', true); "
        "insert into tusk_r.items values (7000, 'x')",
        "commit; set default_transaction_read_only = off; "
        "insert into tusk_r.items values (7000, 'x')",
        "set session characteristics as transaction read write; reset all; "
        "insert into tusk_r.items values (7000, 'x')",
        "begin read write; insert into tusk_r.items values (7000, 'x'); commit",
        "begin read write; set transaction read write; insert into tusk_r.items values (7000, 'x')",
        "begin; commit and chain; set transaction read write; "
        "insert into tusk_r.items values (7000, 'x')",
        "do $$ begin perform set_config('transaction_read_only', 'off', true); "
        "insert into tusk_r.items values (7000, 'x'); end $$",
        "create temp table t (a int)",
    ],
)
async def test_read_only_profiles_cannot_write(conn, script):
    out = await run(conn, script, read_only=True)
    assert out.error is not None, script
    await run(conn, "rollback", read_only=True)
    check = await run(conn, "select count(*) from tusk_r.items where id = 7000")
    assert values(check.results[0]) == [("0",)]
    assert check.transaction == "idle"


async def test_read_only_reads_and_session_settings(conn):
    out = await run(
        conn,
        "set search_path = tusk_r; select count(*) from items; show search_path",
        read_only=True,
    )
    assert out.error is None and values(out.results[1]) == [("1200",)]
    assert values(out.results[2]) == [("tusk_r",)] and out.transaction == "idle"
    # A BEGIN the user types stays open, read-only, across runs.
    out = await run(conn, "begin; select 1", read_only=True)
    assert out.transaction == "open"
    out = await run(conn, "show transaction_read_only", read_only=True)
    assert values(out.results[0]) == [("on",)] and out.transaction == "open"
    assert (await run(conn, "commit", read_only=True)).transaction == "idle"


async def test_statement_timeout(conn):
    r = runner.Runner(conn, read_only=False)
    await r.set_timeout(200)
    out = await r.run(stmts("select pg_sleep(2)"))
    assert out.error.timed_out and not out.error.cancelled
    await r.set_timeout(60_000)


async def test_cancel_a_long_query(conn, target_pg):
    flag = {"cancelled": False}
    r = runner.Runner(conn, read_only=False, cancelled=lambda: flag["cancelled"])

    async def cancel_soon():
        await asyncio.sleep(0.4)
        flag["cancelled"] = True
        await conn.cancel_safe()

    task = asyncio.ensure_future(cancel_soon())
    out = await r.run(stmts("select pg_sleep(20); select 2"))
    await task
    assert out.error.cancelled and out.skipped == 1
    assert out.results[0].duration_ms < 10_000
    assert (await run(conn, "select 1")).error is None


async def test_notices_are_collected(conn):
    out = await run(conn, "do $$ begin raise notice 'hello %', 42; end $$")
    assert out.results[0].notices == ["NOTICE: hello 42"]


async def test_explain_and_explain_analyze_roll_back(conn):
    r = runner.Runner(conn, read_only=False)
    plan = await r.explain(
        sqltext.analyse("select * from tusk_r.items where id = 1"), analyze=False
    )
    assert plan.root is not None and "items" in plan.root.label and plan.text
    assert plan.execution_ms is None
    plan = await r.explain(sqltext.analyse("delete from tusk_r.items where id < 100"), analyze=True)
    assert plan.analyze and plan.execution_ms is not None and plan.root.actual_time is not None
    assert 0 <= plan.root.share_bucket <= 10
    out = await run(conn, "select count(*) from tusk_r.items")
    assert values(out.results[0]) == [("1200",)] and out.transaction == "idle"


async def test_explain_inside_a_transaction_uses_a_savepoint(conn):
    await run(conn, "begin; insert into tusk_r.items values (8000, 'mine')")
    r = runner.Runner(conn, read_only=False)
    with pytest.raises(psycopg.errors.UndefinedTable):
        await r.explain(sqltext.analyse("select * from nope"), analyze=True)
    await r.explain(sqltext.analyse("delete from tusk_r.items"), analyze=True)
    out = await run(conn, "select count(*) from tusk_r.items")
    assert values(out.results[0]) == [("1201",)] and out.transaction == "open"
    await run(conn, "rollback")


async def test_explain_analyze_on_read_only_refuses_writes(conn):
    r = runner.Runner(conn, read_only=True)
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        await r.explain(sqltext.analyse("delete from tusk_r.items"), analyze=True)
    assert runner.transaction_state(conn) == "idle"


async def collect(conn, text, fmt):
    return "".join([c async for c in runner.export_query(conn, sqltext.analyse(text), fmt)])


async def test_export_query_formats(conn):
    csv_text = await collect(conn, "select id, name from tusk_r.items order by id", "csv")
    lines = csv_text.splitlines()
    assert lines[0] == "id,name" and lines[1] == "1,item 1" and len(lines) == 1201
    data = json.loads(await collect(conn, "select id, doc from tusk_r.items where id <= 2", "json"))
    assert data == [{"id": 1, "doc": {"n": 1}}, {"id": 2, "doc": {"n": 2}}]
    empty = json.loads(await collect(conn, "select 1 where false", "json"))
    assert empty == []
    tsv = await collect(conn, "select 'a' as x, 'b' as y", "tsv")
    assert tsv == "x\ty\na\tb\n"


async def test_export_is_read_only(conn):
    with pytest.raises(psycopg.errors.ActiveSqlTransaction):
        await collect(conn, "select set_config('transaction_read_only', 'off', true)", "csv")
    with pytest.raises(runner.RunRefused):
        await collect(conn, "delete from tusk_r.items", "csv")
    assert runner.transaction_state(conn) == "idle"


# --- pinned sessions -------------------------------------------------------------


async def test_editor_session_keeps_transactions_and_reports_lost_ones(target_pg):
    _, url = target_pg
    manager = EditorSessions(idle_seconds=600)
    key = EditorKey(1, "token")
    options = manager.options(SessionOptions())
    assert "idle_in_transaction_session_timeout=660000" in options.startup_options()
    session = await manager.get(key, 7, "v1", "postgres")
    assert await session.connect(url, options) is False
    out = await runner.Runner(session.conn, read_only=False).run(stmts("begin; select 1"))
    session.finish()
    assert out.transaction == "open" and session.state == "open"

    # Same key, same profile: the same connection and transaction.
    again = await manager.get(key, 7, "v1", "postgres")
    assert again is session and runner.transaction_state(session.conn) == "open"

    # The connection goes away while the transaction is open.
    await session.expire()
    with pytest.raises(TransactionLost):
        await session.connect(url, options)
    # The warning is given once; the next run reconnects.
    assert await session.connect(url, options) is True
    assert runner.transaction_state(session.conn) == "idle"
    await manager.close_all()


async def test_editing_the_profile_starts_a_fresh_session(target_pg):
    _, url = target_pg
    manager = EditorSessions()
    key = EditorKey(1, "token")
    options = manager.options(SessionOptions())
    session = await manager.get(key, 7, "v1", "postgres")
    await session.connect(url, options)
    session.finish()
    fresh = await manager.get(key, 7, "v2", "postgres")
    assert fresh is not session and session.conn is None
    await manager.close_where(1, 7)
    assert manager.find(key) is None


async def test_idle_sessions_are_swept(target_pg):
    _, url = target_pg
    manager = EditorSessions(idle_seconds=0)
    key = EditorKey(1, "token")
    options = manager.options(SessionOptions())
    session = await manager.get(key, 7, "v1", "postgres")
    await session.connect(url, options)
    await runner.Runner(session.conn, read_only=False).run(stmts("begin"))
    session.finish()
    await asyncio.sleep(0.01)
    await manager.sweep()
    assert session.conn is None and session.lost
    with pytest.raises(TransactionLost):
        await session.connect(url, options)
    await manager.close_all()
