"""Splitting and classifying editor SQL (no server needed)."""

import pytest

from tusk.core.pg import sqltext


def texts(script):
    return [s.text for s in sqltext.split(script)]


def test_split_basic_and_offsets():
    script = "select 1;\n\n  select 2 ;select 3"
    stmts = sqltext.split(script)
    assert [s.text for s in stmts] == ["select 1", "select 2", "select 3"]
    for s in stmts:
        assert script[s.start : s.end] == s.text


def test_split_skips_empty_statements_and_keeps_leading_comments():
    assert texts(";;  ; -- only a comment\n;") == []
    assert texts("-- why\nselect 1; /* trailing */") == ["-- why\nselect 1"]


@pytest.mark.parametrize(
    "script",
    [
        "select 'a;b'",
        "select 'it''s; fine'",
        'select "semi;colon" from t',
        "select E'back\\'slash; still' ",
        "select $$ ; $$",
        "select $fn$ ; $x$ ; $fn$",
        "select /* a; /* nested; */ still; */ 1",
        "select U&'d\\0061t;a'",
        "select (1; 2)",
        "select x$y$z from t",
    ],
)
def test_semicolons_inside_literals_and_comments_do_not_split(script):
    assert len(sqltext.split(script)) == 1


def test_dollar_params_are_not_dollar_quotes():
    assert texts("select $1; select $2") == ["select $1", "select $2"]


def test_begin_atomic_function_bodies_stay_whole():
    script = (
        "CREATE OR REPLACE FUNCTION f(a int) RETURNS int LANGUAGE sql\n"
        "BEGIN ATOMIC\n  SELECT 1;\n  SELECT CASE WHEN a > 0 THEN 1 ELSE 2 END;\nEND;\n"
        "select 2"
    )
    stmts = texts(script)
    assert len(stmts) == 2 and stmts[0].endswith("END") and stmts[1] == "select 2"
    # An ordinary transaction block is still split.
    assert texts("BEGIN; select 1; END;") == ["BEGIN", "select 1", "END"]


def test_unterminated_literals_run_to_the_end():
    assert texts("select 'oops; select 2") == ["select 'oops; select 2"]
    # A trailing comment, closed or not, is not part of the statement.
    assert texts("select 1 /* never closed; select 2") == ["select 1"]


def kind(sql_text):
    return sqltext.analyse(sql_text)


@pytest.mark.parametrize(
    "text",
    [
        "SELECT 1",
        "values (1)",
        "TABLE t",
        "show search_path",
        "with x as (select 1) select * from x",
        "(select 1)",
        "explain delete from t",
        "set search_path = app",
        "begin",
        "commit",
        "savepoint a",
        "select * from t for update",
    ],
)
def test_reads_are_not_writes(text):
    assert not kind(text).is_write


@pytest.mark.parametrize(
    "text",
    [
        "insert into t values (1)",
        "update t set a = 1 where b",
        "create table t (a int)",
        "select * into t2 from t",
        "with d as (delete from t returning *) select * from d",
        "with x as (select 1) insert into t select * from x",
        "explain analyze insert into t values (1)",
        "explain (analyze, buffers) update t set a = 1",
        "vacuum",
        "do $$ begin end $$",
        "call p()",
        "grant select on t to bob",
        "prepare transaction 'x'",
        "frobnicate",
    ],
)
def test_writes(text):
    assert kind(text).is_write


def test_cursorable_queries():
    assert kind("select 1").cursorable
    assert kind("with x as (select 1) select * from x").cursorable
    assert kind("TABLE t").cursorable
    assert not kind("select * into t2 from t").cursorable
    assert not kind("with d as (delete from t returning *) select * from d").cursorable
    assert not kind("insert into t values (1) returning *").cursorable
    assert not kind("show all").cursorable


@pytest.mark.parametrize(
    ("text", "danger"),
    [
        ("drop table t", "drop"),
        ("TRUNCATE t", "truncate"),
        ("delete from t", "delete_all"),
        ("update t set a = 1", "update_all"),
        ("alter table t drop column a", "drop"),
        ("with x as (select 1 where true) delete from t", "delete_all"),
        ("explain analyze delete from t", "delete_all"),
        ("delete from t where id = 1", ""),
        ("update t set a = (select 1 where true) where id = 2", ""),
        ("update t set a = 1 where current of c", ""),
        ("explain delete from t", ""),
        ("explain (analyze off) delete from t", ""),
        ("alter table t drop constraint c", ""),
    ],
)
def test_dangerous_statements(text, danger):
    assert kind(text).danger == danger


def test_where_inside_a_subquery_does_not_count():
    assert kind("delete from t using (select 1 where true) s").danger == "delete_all"


def test_transaction_control():
    assert kind("BEGIN ISOLATION LEVEL SERIALIZABLE").txn == "begin"
    assert kind("start transaction").txn == "begin"
    for text in ("commit", "END", "abort", "rollback", "rollback and chain"):
        assert kind(text).txn == "end", text
    assert kind("rollback to savepoint a").txn == ""
    assert kind("commit prepared 'x'").is_write


def test_client_copy_is_flagged():
    assert kind("copy t from stdin").client_copy
    assert kind("COPY (select 1) TO STDOUT with csv").client_copy
    assert not kind("copy t to '/tmp/x.csv'").client_copy


def test_summary_is_first_line():
    stmt = kind("\n  select a,\n b from t")
    assert stmt.summary == "select a,"
    assert len(kind("select " + "x" * 300).summary) == 120


def test_redact_passwords():
    script = (
        "create role a login password 'secret1';\n"
        "ALTER USER b WITH ENCRYPTED PASSWORD $$secret2$$;\n"
        "create user mapping for c server s options (user 'c', password 'secret3');\n"
        "select 'password', 'not secret'"
    )
    out = sqltext.redact(script)
    for secret in ("secret1", "secret2", "secret3"):
        assert secret not in out
    assert out.count(sqltext.REDACTED) == 3
    assert "'not secret'" in out and "user 'c'" in out


def test_redact_leaves_other_text_alone():
    script = "select 1; -- password 'x' in a comment\nupdate users set password = 'kept'"
    assert sqltext.redact(script) == script


def test_lexer_survives_hostile_text():
    hostile = 'select \'\\\'; drop table x; --\' ; "a""b;" ; $tag$ $tag ; $tag$; \x00 ; 表;'
    stmts = sqltext.split(hostile)
    assert stmts  # no exception, offsets line up
    for s in stmts:
        assert hostile[s.start : s.end] == s.text


@pytest.mark.parametrize(
    ("schema", "table", "expected"),
    [
        ("public", "orders", 'FROM "public"."orders"'),
        ('we"ird', "a b", 'FROM "we""ird"."a b"'),
        ("s", "50%; DROP TABLE x; --", 'FROM "s"."50%; DROP TABLE x; --"'),
    ],
)
def test_select_all_quotes_hostile_names(schema, table, expected):
    text = sqltext.select_all(schema, table)
    assert text.startswith("SELECT *\n") and expected in text and text.endswith("LIMIT 100;")
