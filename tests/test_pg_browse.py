"""Catalog and browse queries against every supported Postgres major version."""

import json

import psycopg
import pytest
from psycopg import sql

from tusk.core.pg import browse, catalog
from tusk.core.pg.browse import BrowseError, BrowseQuery, Filter, Sort
from tusk.core.pg.compose import Ident
from tusk.core.pg.session import SessionOptions, connect

pytestmark = pytest.mark.pg

HOSTILE = [
    'weird "quoted" name',
    "semi;colon; DROP TABLE x; --",
    "ünïcødé 表",
    "Mixed Case",
    "back\\slash",
    "per%cent %s",
    "a/b?c=d",
]


@pytest.fixture
async def conn(target_pg):
    _, url = target_pg
    async with await connect(url) as conn:
        # Each test gets a private schema, dropped afterwards.
        await conn.execute("DROP SCHEMA IF EXISTS tusk_t CASCADE")
        await conn.execute("CREATE SCHEMA tusk_t")
        yield conn
        await conn.execute("DROP SCHEMA IF EXISTS tusk_t CASCADE")


async def make_people(conn, rows=25):
    await conn.execute(
        """
        CREATE TABLE tusk_t.people (
            id int PRIMARY KEY,
            name text,
            score numeric,
            doc jsonb,
            blob bytea
        );
        COMMENT ON TABLE tusk_t.people IS 'People <b>bold</b>';
        """
    )
    await conn.execute(
        """
        INSERT INTO tusk_t.people
        SELECT g, CASE WHEN g = 3 THEN NULL WHEN g = 4 THEN '' ELSE 'person ' || g END,
               g * 1.5, jsonb_build_object('n', g), decode('deadbeef', 'hex')
        FROM generate_series(1, %s) g
        """,
        [rows],
    )
    await conn.execute("ANALYZE tusk_t.people")
    return await catalog.get_relation(conn, "tusk_t", "people")


# --- Catalog -----------------------------------------------------------------


async def test_schemas_hide_system_ones_by_default(conn):
    names = [s.name for s in await catalog.list_schemas(conn, include_system=False)]
    assert "tusk_t" in names and "public" in names
    assert "pg_catalog" not in names and "information_schema" not in names
    with_system = await catalog.list_schemas(conn, include_system=True)
    assert {"pg_catalog", "information_schema"} <= {s.name for s in with_system}
    assert all(not s.name.startswith("pg_toast") for s in with_system)


async def test_databases_list_current(conn):
    dbs = await catalog.list_databases(conn)
    assert any(d.is_current and d.name == "postgres" for d in dbs)
    assert all(not d.name.startswith("template") for d in dbs)


async def test_objects_of_every_kind(conn):
    await make_people(conn)
    await conn.execute(
        """
        CREATE VIEW tusk_t.v AS SELECT 1 AS x;
        CREATE MATERIALIZED VIEW tusk_t.mv AS SELECT 1 AS x;
        CREATE SEQUENCE tusk_t.seq;
        CREATE FUNCTION tusk_t.f(a int) RETURNS int LANGUAGE sql AS 'SELECT a';
        CREATE FUNCTION tusk_t.f(a text) RETURNS text LANGUAGE sql AS 'SELECT a';
        CREATE TYPE tusk_t.mood AS ENUM ('ok');
        CREATE TYPE tusk_t.pair AS (a int, b int);
        CREATE DOMAIN tusk_t.posint AS int CHECK (VALUE > 0);
        CREATE TABLE tusk_t.parted (id int) PARTITION BY RANGE (id);
        CREATE TABLE tusk_t.parted_1 PARTITION OF tusk_t.parted FOR VALUES FROM (0) TO (10);
        """
    )
    objects = await catalog.list_objects(conn, ["tusk_t"])
    kinds = {(o.name, o.kind) for o in objects}
    assert {
        ("people", "r"),
        ("v", "v"),
        ("mv", "m"),
        ("seq", "S"),
        ("mood", "enum"),
        ("pair", "composite"),
        ("posint", "domain"),
        ("parted", "p"),
    } <= kinds
    # Partitions are listed under their parent only; overloads both appear.
    assert ("parted_1", "r") not in kinds
    assert sorted(o.arguments for o in objects if o.name == "f") == ["a integer", "a text"]
    # The composite type behind a table is not listed as a type.
    assert ("people", "composite") not in kinds

    groups = catalog.group_objects(objects)
    assert [g.id for g in groups] == [
        "tables",
        "views",
        "matviews",
        "sequences",
        "functions",
        "types",
    ]

    found = await catalog.list_objects(conn, ["tusk_t"], q="PEO")
    assert [o.name for o in found] == ["people"]


async def test_relation_description(conn):
    rel = await make_people(conn)
    assert rel.kind == "r" and rel.primary_key == ("id",)
    assert rel.column_names == ("id", "name", "score", "doc", "blob")
    assert rel.estimate == 25
    assert rel.comment == "People <b>bold</b>"
    assert rel.column("score").is_numeric and rel.column("doc").is_json
    assert rel.column("id").is_pk and rel.column("id").not_null
    assert await catalog.get_relation(conn, "tusk_t", "missing") is None


async def test_never_analysed_table_has_no_estimate(conn):
    await conn.execute("CREATE TABLE tusk_t.fresh (id int)")
    rel = await catalog.get_relation(conn, "tusk_t", "fresh")
    assert rel.identity == "ctid"
    info = await (
        await conn.execute("SELECT current_setting('server_version_num')::int")
    ).fetchone()
    if info[0] >= 140000:
        assert rel.estimate is None


@pytest.mark.parametrize("name", HOSTILE)
async def test_hostile_names_through_catalog_and_browse(conn, name):
    table = Ident("tusk_t", name)
    await conn.execute(
        sql.SQL("CREATE TABLE {} ({} int PRIMARY KEY, {} text)").format(
            table, Ident(name), Ident(name + "_v")
        ),
        [],
    )
    await conn.execute(sql.SQL("INSERT INTO {} VALUES (1, %s), (2, 'x')").format(table), [name])
    objects = await catalog.list_objects(conn, ["tusk_t"], q=name)
    assert [o.name for o in objects] == [name]
    rel = await catalog.get_relation(conn, "tusk_t", name)
    assert rel.primary_key == (name,)

    query = BrowseQuery(filters=[Filter(name + "_v", "eq", name)], sort=Sort(name, True))
    page = await browse.fetch_page(conn, rel, query)
    assert [[c.value for c in r.cells] for r in page.rows] == [["1", name]]
    for op in ("contains", "starts", "ends"):
        page = await browse.fetch_page(
            conn, rel, BrowseQuery(filters=[Filter(name + "_v", op, name)])
        )
        assert len(page.rows) == 1, op

    row = await browse.fetch_row(conn, rel, key=page.rows[0].key)
    assert row.cells[1].value == name
    assert await browse.exact_count(conn, rel, BrowseQuery()) == 2

    chunks = [c async for c in browse.export_rows(conn, rel, BrowseQuery(), "sql")]
    inserts = "".join(chunks)
    await conn.execute(sql.SQL("TRUNCATE {}").format(table), [])
    await conn.execute(inserts)
    assert await browse.exact_count(conn, rel, BrowseQuery()) == 2


# --- Paging ------------------------------------------------------------------


async def test_keyset_paging_forwards_and_backwards(conn):
    rel = await make_people(conn, rows=25)
    q = BrowseQuery(page_size=10)
    p1 = await browse.fetch_page(conn, rel, q)
    assert p1.keyset and p1.has_next and not p1.has_prev
    assert [r.cells[0].value for r in p1.rows] == [str(i) for i in range(1, 11)]

    after = browse.decode_token(p1.next_cursor)
    p2 = await browse.fetch_page(conn, rel, BrowseQuery(page_size=10, after=after))
    assert [r.cells[0].value for r in p2.rows] == [str(i) for i in range(11, 21)]
    assert p2.has_prev and p2.has_next

    p3 = await browse.fetch_page(
        conn, rel, BrowseQuery(page_size=10, after=browse.decode_token(p2.next_cursor))
    )
    assert [r.cells[0].value for r in p3.rows] == [str(i) for i in range(21, 26)]
    assert not p3.has_next and p3.has_prev

    back = await browse.fetch_page(
        conn, rel, BrowseQuery(page_size=10, before=browse.decode_token(p3.prev_cursor))
    )
    assert [r.cells[0].value for r in back.rows] == [str(i) for i in range(11, 21)]
    assert back.has_prev and back.has_next

    first = await browse.fetch_page(
        conn, rel, BrowseQuery(page_size=10, before=browse.decode_token(back.prev_cursor))
    )
    assert [r.cells[0].value for r in first.rows] == [str(i) for i in range(1, 11)]
    assert not first.has_prev


async def test_keyset_descending_on_primary_key(conn):
    rel = await make_people(conn, rows=25)
    q = BrowseQuery(page_size=10, sort=Sort("id", descending=True))
    p1 = await browse.fetch_page(conn, rel, q)
    assert p1.keyset
    assert [r.cells[0].value for r in p1.rows] == [str(i) for i in range(25, 15, -1)]
    q2 = BrowseQuery(page_size=10, sort=Sort("id", True), after=browse.decode_token(p1.next_cursor))
    p2 = await browse.fetch_page(conn, rel, q2)
    assert [r.cells[0].value for r in p2.rows] == [str(i) for i in range(15, 5, -1)]


async def test_offset_paging_for_other_sorts(conn):
    rel = await make_people(conn, rows=25)
    q = BrowseQuery(page_size=10, sort=Sort("score", True), offset=10)
    page = await browse.fetch_page(conn, rel, q)
    assert not page.keyset and page.has_prev and page.has_next
    assert [r.cells[0].value for r in page.rows] == [str(i) for i in range(15, 5, -1)]


async def test_composite_primary_key_paging(conn):
    await conn.execute(
        "CREATE TABLE tusk_t.pairs (a int, b text, PRIMARY KEY (a, b));"
        "INSERT INTO tusk_t.pairs SELECT g / 3, 'k' || (g % 3) FROM generate_series(0, 11) g"
    )
    rel = await catalog.get_relation(conn, "tusk_t", "pairs")
    assert rel.primary_key == ("a", "b")
    seen = []
    q = BrowseQuery(page_size=5)
    while True:
        page = await browse.fetch_page(conn, rel, q)
        seen += [(r.cells[0].value, r.cells[1].value) for r in page.rows]
        if not page.has_next:
            break
        q = BrowseQuery(page_size=5, after=browse.decode_token(page.next_cursor))
    assert len(seen) == 12 and seen == sorted(seen, key=lambda t: (int(t[0]), t[1]))


async def test_tables_without_a_key_use_ctid_and_views_use_position(conn):
    await conn.execute(
        "CREATE TABLE tusk_t.heap (v text); INSERT INTO tusk_t.heap VALUES ('a'), ('b');"
        "CREATE VIEW tusk_t.hv AS SELECT v FROM tusk_t.heap"
    )
    heap = await catalog.get_relation(conn, "tusk_t", "heap")
    page = await browse.fetch_page(conn, heap, BrowseQuery(sort=Sort("v")))
    row = await browse.fetch_row(conn, heap, key=page.rows[1].key)
    assert row.cells[0].value == "b"

    view = await catalog.get_relation(conn, "tusk_t", "hv")
    assert view.identity == "offset"
    q = BrowseQuery(sort=Sort("v", True))
    row = await browse.fetch_row(conn, view, query=q, position=0)
    assert row.cells[0].value == "b"
    with pytest.raises(BrowseError):
        await browse.fetch_row(conn, view, key="x")


# --- Values ------------------------------------------------------------------


async def test_null_empty_and_truncation(conn):
    rel = await make_people(conn, rows=5)
    await conn.execute("UPDATE tusk_t.people SET name = repeat('x', 5000) WHERE id = 5")
    page = await browse.fetch_page(conn, rel, BrowseQuery())
    names = [r.cells[1] for r in page.rows]
    assert names[2].is_null and not names[2].is_empty
    assert names[3].is_empty and not names[3].is_null
    assert names[4].truncated and len(names[4].value) == browse.CELL_LIMIT
    assert page.rows[0].cells[3].value == '{"n": 1}'
    assert page.rows[0].cells[4].value == "\\xdeadbeef"
    full = await browse.fetch_row(conn, rel, key=page.rows[4].key)
    assert not full.cells[1].truncated and len(full.cells[1].value) == 5000


# --- Filters -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("flt", "expected"),
    [
        (Filter("id", "eq", "2"), [2]),
        (Filter("id", "ne", "2"), [1, 3, 4, 5, 6]),
        (Filter("id", "lt", "3"), [1, 2]),
        (Filter("id", "ge", "5"), [5, 6]),
        (Filter("score", "gt", "7.5"), [6]),
        (Filter("name", "contains", "SON 1"), [1]),
        (Filter("name", "not_contains", "person"), [4]),
        (Filter("name", "starts", "person"), [1, 2, 5, 6]),
        (Filter("name", "ends", " 6"), [6]),
        (Filter("name", "like", "person _"), [1, 2, 5, 6]),
        (Filter("name", "regex", "^person [12]$"), [1, 2]),
        (Filter("id", "in", "1, 5,6"), [1, 5, 6]),
        (Filter("name", "null"), [3]),
        (Filter("name", "not_null"), [1, 2, 4, 5, 6]),
        (Filter("doc", "contains", '"n": 2'), [2]),
        (Filter("name", "contains", "%"), []),
        (Filter("name", "contains", "_"), []),
    ],
)
async def test_filter_operators(conn, flt, expected):
    rel = await make_people(conn, rows=6)
    page = await browse.fetch_page(conn, rel, BrowseQuery(filters=[flt]))
    assert [int(r.cells[0].value) for r in page.rows] == expected


async def test_match_any_and_raw_where(conn):
    rel = await make_people(conn, rows=6)
    q = BrowseQuery(filters=[Filter("id", "eq", "1"), Filter("id", "eq", "2")], match_any=True)
    assert [r.cells[0].value for r in (await browse.fetch_page(conn, rel, q)).rows] == ["1", "2"]
    q = BrowseQuery(
        filters=[Filter("id", "lt", "5")], where="name LIKE 'person%' -- trailing comment"
    )
    assert [r.cells[0].value for r in (await browse.fetch_page(conn, rel, q)).rows] == ["1", "2"]
    assert await browse.exact_count(conn, rel, q) == 2


async def test_raw_where_cannot_write_or_stack_statements(conn):
    rel = await make_people(conn, rows=3)
    await conn.execute("CREATE SEQUENCE tusk_t.s")
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        await browse.fetch_page(conn, rel, BrowseQuery(where="nextval('tusk_t.s') > 0"))
    with pytest.raises(psycopg.Error):
        await browse.fetch_page(conn, rel, BrowseQuery(where="true); DROP TABLE tusk_t.people; --"))
    assert await catalog.get_relation(conn, "tusk_t", "people") is not None


async def test_bad_filter_value_is_a_postgres_error(conn):
    rel = await make_people(conn, rows=3)
    with pytest.raises(psycopg.errors.InvalidTextRepresentation):
        await browse.fetch_page(conn, rel, BrowseQuery(filters=[Filter("id", "eq", "abc")]))


def test_unknown_column_operator_and_bad_tokens():
    rel = catalog.Relation(
        oid=1,
        schema="s",
        name="t",
        kind="r",
        estimate=None,
        columns=(),
        primary_key=(),
        comment=None,
    )
    with pytest.raises(BrowseError):
        browse.filter_sql(rel, Filter("nope", "eq", "1"))
    with pytest.raises(BrowseError):
        browse.decode_token("!!!")
    with pytest.raises(BrowseError):
        browse.decode_token(browse.encode_token(["a"]), length=2)
    assert browse.decode_token(browse.encode_token(["a", "ü"])) == ("a", "ü")


# --- Export ------------------------------------------------------------------


async def test_exports(conn):
    rel = await make_people(conn, rows=4)
    q = BrowseQuery(sort=Sort("id"))
    csv_text = "".join([c async for c in browse.export_rows(conn, rel, q, "csv")])
    lines = csv_text.splitlines()
    assert lines[0] == "id,name,score,doc,blob"
    assert lines[1] == '1,person 1,1.5,"{""n"": 1}",\\xdeadbeef'
    assert lines[3].startswith("3,,4.5")

    tsv_text = "".join([c async for c in browse.export_rows(conn, rel, q, "tsv")])
    assert tsv_text.splitlines()[0] == "id\tname\tscore\tdoc\tblob"

    data = json.loads("".join([c async for c in browse.export_rows(conn, rel, q, "json")]))
    assert data[0]["id"] == 1 and data[0]["doc"] == {"n": 1} and data[2]["name"] is None
    assert data[0]["score"] == 1.5

    page = await browse.fetch_page(conn, rel, q)
    keys = [page.rows[1].key, page.rows[3].key]
    picked = json.loads(
        "".join([c async for c in browse.export_rows(conn, rel, q, "json", keys=keys)])
    )
    assert [r["id"] for r in picked] == [2, 4]

    empty = json.loads(
        "".join(
            [c async for c in browse.export_rows(conn, rel, BrowseQuery(where="false"), "json")]
        )
    )
    assert empty == []


async def test_read_only_session_still_browses(target_pg):
    _, url = target_pg
    async with await connect(url, SessionOptions(read_only=True)) as conn:
        rel = await catalog.get_relation(conn, "pg_catalog", "pg_class")
        assert rel is not None
        page = await browse.fetch_page(conn, rel, BrowseQuery(page_size=5))
        assert len(page.rows) == 5


async def test_count_timeout(conn):
    rel = await make_people(conn, rows=3)
    with pytest.raises(psycopg.errors.QueryCanceled):
        await browse.exact_count(
            conn, rel, BrowseQuery(where="pg_sleep(0.2) IS NOT NULL"), timeout_ms=20
        )
    # SET LOCAL ends with the transaction: the session timeout is back.
    assert await browse.exact_count(conn, rel, BrowseQuery()) == 3
    cur = await conn.execute("SHOW statement_timeout")
    assert (await cur.fetchone())[0] == "1min"
