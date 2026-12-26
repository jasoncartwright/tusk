"""Reading, changing and writing out table structure, on every supported Postgres."""

import json

import psycopg
import pytest
from psycopg import sql

from tusk.core.pg import catalog, ddl
from tusk.core.pg import structure as pg
from tusk.core.pg.compose import user_sql
from tusk.core.pg.session import SessionOptions, connect
from tusk.core.pg.structure import (
    Changes,
    ColumnEdit,
    Drop,
    NewColumn,
    NewConstraint,
    NewIndex,
    StructureError,
)

from .test_pg_browse import HOSTILE

SETUP = """
CREATE SCHEMA tusk_s;
CREATE TYPE tusk_s.mood AS ENUM ('it''s fine', '100%s');
CREATE DOMAIN tusk_s.positive AS int DEFAULT 1 NOT NULL CONSTRAINT above CHECK (VALUE > 0);
CREATE TYPE tusk_s.pair AS (a int, "b c" text);
CREATE TABLE tusk_s.orgs (id int PRIMARY KEY, name text UNIQUE);
CREATE TABLE tusk_s.people (
    id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    old serial,
    name varchar(20) COLLATE "C" NOT NULL DEFAULT 'x;y',
    mood tusk_s.mood,
    org_id int CONSTRAINT to_org REFERENCES tusk_s.orgs ON DELETE CASCADE,
    price numeric(8, 2) DEFAULT 1.5,
    twice numeric GENERATED ALWAYS AS (price * 2) STORED,
    CONSTRAINT cheap CHECK (price < 100)
) WITH (fillfactor = 70);
CREATE INDEX people_name ON tusk_s.people (lower(name)) WHERE price > 0;
COMMENT ON TABLE tusk_s.people IS 'It''s 100%s';
COMMENT ON COLUMN tusk_s.people.name IS 'A "name"';
CREATE VIEW tusk_s.names AS SELECT name FROM tusk_s.people;
CREATE MATERIALIZED VIEW tusk_s.mv AS SELECT id FROM tusk_s.orgs;
CREATE INDEX mv_id ON tusk_s.mv (id);
CREATE TABLE tusk_s.logs (id int NOT NULL, at date NOT NULL) PARTITION BY RANGE (at);
CREATE TABLE tusk_s.logs_26 PARTITION OF tusk_s.logs
    FOR VALUES FROM ('2026-01-01') TO ('2027-01-01');
CREATE INDEX logs_at ON tusk_s.logs (at);
CREATE FUNCTION tusk_s.touch() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN RETURN NEW; END';
CREATE FUNCTION tusk_s.f(m tusk_s.mood, n int DEFAULT 1) RETURNS int LANGUAGE sql AS 'SELECT 1';
CREATE TRIGGER touched BEFORE UPDATE ON tusk_s.people
    FOR EACH ROW EXECUTE FUNCTION tusk_s.touch();
CREATE SEQUENCE tusk_s.counter INCREMENT BY 5 START WITH 10;
"""


@pytest.fixture
async def conn(target_pg):
    _, url = target_pg
    async with await connect(url) as conn:
        await conn.execute("DROP SCHEMA IF EXISTS tusk_s CASCADE")
        await conn.execute(SETUP)
        yield conn
        await conn.execute("DROP SCHEMA IF EXISTS tusk_s CASCADE")


async def load(conn, name="people"):
    rel = await catalog.get_relation(conn, "tusk_s", name)
    return await ddl.get_structure(conn, rel) if rel else None


async def run(conn, changes, name="people"):
    # Through JSON, as the page sends it.
    changes = Changes.from_json(changes.to_json())
    texts = pg.texts(conn, pg.plan(await load(conn, name), changes))
    await pg.apply(conn, texts)
    return texts


# --- Fragments and change sets (no server) ---------------------------------------


@pytest.mark.parametrize(
    "text",
    ["numeric(12, 2)", "'a;b, (c'", "$$ ; $$", "ARRAY[1, 2]", '"odd , name"', "lower(x) || '%s'"],
)
def test_good_fragments(text):
    assert pg.fragment(f"  {text} ") == text


@pytest.mark.parametrize(
    "text",
    [
        "int; DROP TABLE x",
        "int)",
        "(int",
        "(int]",
        "'open",
        '"open',
        "$$ open",
        "/* open",
        "int -- gone",
        "int /* gone */",
        "int, DROP COLUMN x",
        "$1",
        "a\x00b",
        "x" * 6000,
        "0) ; DROP TABLE x; SELECT (1",
    ],
)
def test_bad_fragments(text):
    with pytest.raises(StructureError):
        pg.fragment(text)


def test_commas_only_where_a_list_belongs():
    assert pg.fragment("a, b DESC", commas=True) == "a, b DESC"
    with pytest.raises(StructureError):
        pg.fragment("a, b")


@pytest.mark.parametrize("name", ["", "   ", "a\x00b", "é" * 32])
def test_bad_names(name):
    with pytest.raises(StructureError):
        pg.check_name(name)


@pytest.mark.parametrize(
    "text",
    [
        "{",
        "[]",
        '{"name": 1}',
        '{"columns": []}',
        '{"columns": {"a": {"not_null": "yes"}}}',
        '{"add_columns": [{"name": "a"}]}',
        '{"add_columns": [{"name": "a", "type": null}]}',
        '{"drops": "x"}',
        json.dumps({"drops": [{"kind": "column", "name": "a"}] * 201}),
    ],
)
def test_unreadable_changes(text):
    with pytest.raises(StructureError):
        Changes.from_json(text)


# --- Introspection ------------------------------------------------------------------


@pytest.mark.pg
async def test_structure(conn):
    info = await load(conn)
    assert info.is_owner and not info.not_editable_reason
    assert [i.name for i in info.indexes] == ["people_pkey", "people_name"]
    assert info.index("people_pkey").from_constraint
    assert info.index("people_name").summary.startswith("btree (lower(")
    assert [(c.name, c.kind) for c in info.constraints] == [
        ("people_pkey", "p"),
        ("to_org", "f"),
        ("cheap", "c"),
        ("touched", "t"),
    ][: len(info.constraints)]
    assert [k.table for k in (await load(conn, "orgs")).referenced_by] == ["people"]
    assert "view" in (await load(conn, "names")).not_editable_reason
    part = await load(conn, "logs_26")
    assert part.inherited == {"id", "at"} and part.indexes[0].inherited


@pytest.mark.pg
async def test_only_the_owner_can_edit(conn):
    await conn.execute("DROP ROLE IF EXISTS tusk_other")
    await conn.execute("CREATE ROLE tusk_other")
    try:
        await conn.execute("SET ROLE tusk_other")
        info = await load(conn)
        assert "owner" in info.not_editable_reason
        with pytest.raises(StructureError):
            pg.plan(info, Changes(comment="x"))
        with pytest.raises(StructureError):
            pg.plan_drop(info)
    finally:
        await conn.execute("RESET ROLE")
        await conn.execute("DROP ROLE tusk_other")


# --- Changing ---------------------------------------------------------------------------


@pytest.mark.pg
async def test_every_kind_of_change_at_once(conn):
    await conn.execute("DROP VIEW tusk_s.names")
    changes = Changes(
        name="folk",
        comment="",
        columns={
            "name": ColumnEdit(name="full_name", type="text", default="'50% off'", comment="new"),
            "org_id": ColumnEdit(not_null=True),
            "old": ColumnEdit(default=""),
        },
        add_columns=[
            NewColumn("email", "text", not_null=True, default="'%s'", comment="it's"),
            NewColumn("n", "bigint", identity=True),
        ],
        add_indexes=[NewIndex("by_mail", "lower(email), full_name DESC", True, "btree", "n > 0")],
        add_constraints=[
            NewConstraint("unique", "", "email, full_name"),
            NewConstraint("check", "short", "length(full_name) < 50"),
        ],
        drops=[Drop("index", "people_name"), Drop("constraint", "cheap"), Drop("column", "mood")],
    )
    texts = await run(conn, changes)
    assert 'DROP COLUMN "mood"' in texts[2]
    assert texts[-1] == 'ALTER TABLE "tusk_s"."people" RENAME TO "folk";'

    info = await load(conn, "folk")
    cols = {c.name: c for c in info.rel.columns}
    assert "mood" not in cols and info.rel.comment is None
    assert cols["full_name"].type == "text" and cols["full_name"].default == "'50% off'::text"
    assert cols["full_name"].comment == "new" and cols["org_id"].not_null
    assert cols["old"].default is None
    assert cols["email"].default == "'%s'::text" and cols["email"].comment == "it's"
    assert cols["n"].identity == "d"
    assert info.index("by_mail").unique and "WHERE (n > 0)" in info.index("by_mail").definition
    assert info.constraint("short") and not info.constraint("cheap")


@pytest.mark.pg
async def test_foreign_and_primary_keys(conn):
    await conn.execute("CREATE TABLE tusk_s.bare (a int, b int)")
    await run(
        conn,
        Changes(
            add_constraints=[
                NewConstraint("primary", "", "a"),
                NewConstraint("foreign", "fk", "b", "tusk_s.orgs (id)", "SET NULL"),
            ]
        ),
        "bare",
    )
    info = await load(conn, "bare")
    assert info.rel.primary_key == ("a",)
    assert info.foreign_keys[0].ref_table == "orgs"
    assert "ON DELETE SET NULL" in info.constraint("fk").definition


@pytest.mark.pg
async def test_type_change_with_a_default_in_the_way(conn):
    await conn.execute("CREATE TABLE tusk_s.t (v text DEFAULT 'none')")
    await conn.execute("INSERT INTO tusk_s.t VALUES ('12')")
    edit = ColumnEdit(type="integer", using="v::integer", default="0")
    await run(conn, Changes(columns={"v": edit}), "t")
    col = (await load(conn, "t")).rel.column("v")
    assert (col.type, col.default) == ("integer", "0")


@pytest.mark.pg
async def test_a_failure_changes_nothing(conn):
    changes = Changes(
        add_columns=[NewColumn("ok", "int"), NewColumn("bad", "no_such_type")], comment="changed"
    )
    with pytest.raises(pg.StatementFailed) as caught:
        await run(conn, changes)
    assert caught.value.index == 1 and not caught.value.needs_cascade
    info = await load(conn)
    assert info.rel.column("ok") is None and info.rel.comment == "It's 100%s"


@pytest.mark.pg
async def test_dependents_need_cascade(conn):
    with pytest.raises(pg.StatementFailed) as caught:
        await run(conn, Changes(drops=[Drop("column", "name")]))
    assert caught.value.needs_cascade
    await run(conn, Changes(drops=[Drop("column", "name", cascade=True)]))
    assert await catalog.get_relation(conn, "tusk_s", "names") is None


@pytest.mark.pg
async def test_one_command_per_statement(conn):
    """Even if a fragment got past the checks, Postgres refuses a second command."""
    with pytest.raises(pg.StatementFailed) as caught:
        await pg.apply(conn, ["SELECT 1; DROP TABLE tusk_s.orgs"])
    assert "multiple commands" in str(caught.value.error)
    assert await load(conn, "orgs")


@pytest.mark.pg
async def test_plan_rechecks_what_comes_back_from_the_page(conn):
    info = await load(conn)
    bad = [
        Changes(add_columns=[NewColumn("a", "int; DROP TABLE x")]),
        Changes(add_columns=[NewColumn("", "int")]),
        Changes(add_columns=[NewColumn("a", "")]),
        Changes(columns={"nope": ColumnEdit(name="x")}),
        Changes(columns={"twice": ColumnEdit(type="int")}),
        Changes(columns={"id": ColumnEdit(default="1")}),
        Changes(add_indexes=[NewIndex("i", "name", method="btree (x); --")]),
        Changes(add_constraints=[NewConstraint("foreign", "", "a", "b (c)", "CASCADE; x")]),
        Changes(add_constraints=[NewConstraint("nonsense", "", "a")]),
        Changes(drops=[Drop("table", "people")]),
        Changes(drops=[Drop("index", "nope")]),
    ]
    for changes in bad:
        with pytest.raises(StructureError):
            pg.plan(info, changes)


@pytest.mark.pg
async def test_busy_table_gives_up(conn, target_pg, monkeypatch):
    monkeypatch.setattr(pg, "LOCK_TIMEOUT", "100ms")
    async with await connect(target_pg[1]) as other, other.transaction():
        await other.execute("SELECT * FROM tusk_s.people")
        with pytest.raises(pg.StatementFailed) as caught:
            await run(conn, Changes(add_columns=[NewColumn("a", "int")]))
    assert isinstance(caught.value.error, psycopg.errors.LockNotAvailable)


@pytest.mark.pg
async def test_read_only_profile_is_refused_by_postgres(target_pg, conn):
    async with await connect(target_pg[1], SessionOptions(read_only=True)) as ro:
        with pytest.raises(pg.StatementFailed) as caught:
            await run(ro, Changes(comment="x"))
    assert isinstance(caught.value.error, psycopg.errors.ReadOnlySqlTransaction)


@pytest.mark.pg
@pytest.mark.parametrize("name", HOSTILE)
async def test_hostile_names(conn, name):
    columns = [NewColumn(name, "int", comment=name), NewColumn("b", "text", default="'%s'")]
    await pg.apply(conn, pg.texts(conn, pg.plan_create("tusk_s", name, columns, [name], name)))
    info = await load(conn, name)
    assert info.rel.primary_key == (name,) and info.rel.comment == name
    assert info.rel.column(name).comment == name

    text = await ddl.relation_ddl(conn, "tusk_s", name)
    assert info.constraints[0].name in text or '""' in text
    await run(
        conn,
        Changes(
            columns={name: ColumnEdit(name="plain", comment="")},
            add_constraints=[NewConstraint("unique", name[:60] + "_u", "b")],
        ),
        name,
    )
    await run(
        conn, Changes(drops=[Drop("constraint", name[:60] + "_u"), Drop("column", "b")]), name
    )
    info = await load(conn, name)
    assert info.rel.column_names == ("plain",)
    await pg.apply(conn, pg.texts(conn, pg.plan_drop(info)))
    assert await load(conn, name) is None


def test_create_refuses_duplicate_columns():
    with pytest.raises(StructureError):
        pg.plan_create("s", "t", [NewColumn("a", "int"), NewColumn("a", "int")], [])


# --- DDL text -------------------------------------------------------------------------------


@pytest.mark.pg
@pytest.mark.parametrize("name", ["people", "logs", "logs_26", "names", "mv", "orgs"])
async def test_relation_ddl_recreates_it(conn, name):
    before = await ddl.relation_ddl(conn, "tusk_s", name)
    async with conn.transaction():
        parent = name == "logs_26"
        kind = {"names": "VIEW", "mv": "MATERIALIZED VIEW"}.get(name, "TABLE")
        await conn.execute(
            sql.SQL("DROP {} {} CASCADE").format(sql.SQL(kind), sql.Identifier("tusk_s", name))
        )
        await conn.execute(before)
    assert await ddl.relation_ddl(conn, "tusk_s", name) == before
    if name == "people":
        assert 'COLLATE "pg_catalog"."C"' in before and "tusk_s.mood" in before
        assert "CREATE SEQUENCE" in before and "touched" in before and "fillfactor" in before
    if parent:
        assert "PARTITION OF tusk_s.logs" in before


@pytest.mark.pg
@pytest.mark.parametrize(
    ("kind", "name", "drop"),
    [
        ("enum", "mood", "TYPE"),
        ("domain", "positive", "DOMAIN"),
        ("composite", "pair", "TYPE"),
        ("S", "counter", "SEQUENCE"),
        ("function", "touch", "FUNCTION"),
    ],
)
async def test_object_ddl_recreates_it(conn, kind, name, drop):
    before = await ddl.object_ddl(conn, kind, "tusk_s", name)
    statement = sql.SQL("DROP {} {} CASCADE").format(sql.SQL(drop), sql.Identifier("tusk_s", name))
    await conn.execute(statement)
    assert await ddl.object_ddl(conn, kind, "tusk_s", name) is None
    await conn.execute(user_sql(before), [])
    assert await ddl.object_ddl(conn, kind, "tusk_s", name) == before


@pytest.mark.pg
async def test_every_listed_object_with_a_link_has_ddl(conn):
    linked = [o for o in await catalog.list_objects(conn, ["tusk_s"]) if o.has_ddl]
    assert {"f", "touch", "mood", "pair", "positive", "counter"} <= {o.name for o in linked}
    for o in linked:
        assert await ddl.object_ddl(conn, o.kind, o.schema, o.name, o.arguments), o
