"""Reading CSV files, and importing them end to end."""

import codecs
import re

import pytest
from asgiref.sync import sync_to_async
from django.core.files.uploadedfile import SimpleUploadedFile
from psycopg import sql

from tusk.connections.models import ConnectionProfile
from tusk.core.pg import csvimport
from tusk.core.pg.compose import Ident
from tusk.core.pg.csvimport import CsvError, Format
from tusk.core.pg.session import connect
from tusk.importer.uploads import Uploads, uploads

from .test_browser import XSS, seeded, url
from .test_editing import fetch, hidden, signed_in
from .test_pg_browse import HOSTILE

__all__ = ["seeded"]


@pytest.fixture
def csv_file(tmp_path):
    def write(content, encoding="utf-8"):
        path = tmp_path / "file.csv"
        path.write_bytes(content if isinstance(content, bytes) else content.encode(encoding))
        return path

    return write


# --- Reading -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("a,b\n1,x\n", Format()),
        ('a;b\n"1;2";x\n3;4\n', Format(delimiter=";")),
        ("a\tb\n1\tx,y\n", Format(delimiter="\t")),
        ("a|b\n1|2\n", Format(delimiter="|")),
        ("1,x\n2,y\n", Format(header=False)),
        ("just one\nvalue\n", Format()),
        ("naïve,b\n1,2\n".encode("cp1252"), Format(encoding="cp1252")),
        ("a,b\n1,ü\n".encode("utf-16"), Format(encoding="utf-16")),
        (codecs.BOM_UTF8 + b"a,b\n1,2\n", Format()),
    ],
)
def test_detect(csv_file, content, expected):
    path = csv_file(content)
    assert csvimport.detect(path) == expected
    assert "\ufeff" not in csvimport.scan(path, expected).columns[0].name


def types(path, fmt=None, **kwargs):
    return [c.type for c in csvimport.scan(path, fmt or Format(), **kwargs).columns]


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        (["1", "-20", ""], "integer"),
        (["1", "3000000000"], "bigint"),
        (["1", "99999999999999999999"], "numeric"),
        (["1", "2.50", "1e5"], "numeric"),
        (["007", "012"], "text"),
        (["true", "FALSE"], "boolean"),
        (["2026-01-31", "2026-02-28"], "date"),
        (["2026-02-30"], "text"),
        (["2026-01-31", "2026-01-31 10:00"], "timestamp"),
        (["2026-01-31T10:00:00Z", "2026-01-31 10:00+01:00"], "timestamptz"),
        (["2026-01-31T10:00:00Z", "2026-01-31 10:00"], "text"),
        (["2026-01-31 25:00"], "text"),
        (["0b1c2d3e-0000-4000-8000-123456789abc"], "uuid"),
        (["1", "x"], "text"),
        (["", ""], "text"),
        (["١٢"], "text"),
    ],
)
def test_types(csv_file, values, expected):
    path = csv_file("k,v\n" + "".join(f"k,{v}\n" for v in values))
    assert types(path)[1] == expected


def test_nulls(csv_file):
    path = csv_file('a,b\n"",\nx,y\n')
    rows = {
        nulls: next(csvimport.read_rows(path, Format(nulls=nulls), 2)) for nulls in csvimport.NULLS
    }
    assert rows == {"unquoted": ["", None], "empty": [None, None], "none": ["", ""]}


def test_unreadable_files(csv_file):
    for content, fmt, words in (
        ("", Format(), "empty"),
        ("a,b\n1,2\n\n1,2,3\n", Format(), "Line 4 has 3 values, but the first line has 2"),
        ('a,b\n1,"2\n', Format(), "can't be read as CSV"),
        (b"a,b\n\xff,2\n", Format(), "isn't UTF-8"),
        (",".join("a" * 1601), Format(), "A table can have 1,600"),
    ):
        with pytest.raises(CsvError, match=words):
            csvimport.scan(csv_file(content), fmt)


def test_scan_stops_at_its_limit(csv_file):
    path = csv_file("a\n" + "1\n" * 10 + "x\n")
    scan = csvimport.scan(path, Format(), limit=10)
    assert (scan.rows, scan.complete, scan.columns[0].type) == (10, False, "integer")
    assert csvimport.scan(path, Format(), limit=11).complete


def test_simple_names(csv_file):
    path = csv_file("Order Date,order-date,,2nd %,Prénom," + "é" * 50 + "\n")
    names = csvimport.simple_names(csvimport.scan(path, Format()).columns)
    assert names == ["order_date", "order_date_2", "column_3", "_2nd", "prénom", "é" * 31]


def test_uploads_belong_to_their_owner_and_go_away():
    store = Uploads()
    mine = store.add(1, SimpleUploadedFile("a.csv", b"x"))
    assert store.get(1, mine.token) == mine and mine.path.read_bytes() == b"x"
    assert store.get(2, mine.token) is None
    assert store.take(mine) and not store.take(mine)
    store.put_back(mine)
    for _ in range(5):
        store.add(1, SimpleUploadedFile("b.csv", b"y"))
    assert store.get(1, mine.token) is None and not mine.path.exists()
    store.forget(1)
    assert not store._items


# --- Copying ----------------------------------------------------------------------------


@pytest.mark.pg
@pytest.mark.parametrize("name", HOSTILE)
async def test_hostile_names_and_values(target_pg, csv_file, name):
    tricky = ["\\N", "a\tb", "back\\slash", "100%s", 'q"', "line\nbreak", ""]
    path = csv_file(b"")
    with open(path, "w", newline="") as out:
        import csv

        csv.writer(out, quoting=csv.QUOTE_ALL).writerows([[v] for v in ["head", *tricky]])
    async with await connect(target_pg[1]) as conn:
        await conn.execute("DROP SCHEMA IF EXISTS tusk_i CASCADE; CREATE SCHEMA tusk_i")
        table = Ident("tusk_i", name)
        await conn.execute(sql.SQL("CREATE TABLE {} ({} text)").format(table, Ident(name)), [])
        plan = csvimport.Plan("tusk_i", name, ((0, name),))
        assert await csvimport.run(conn, plan, path, Format(), 1, timeout_ms=5000) == len(tricky)
        found = await (await conn.execute(sql.SQL("SELECT * FROM {}").format(table), [])).fetchall()
        assert [v for (v,) in found] == tricky
        await conn.execute("DROP SCHEMA tusk_i CASCADE")


# --- The pages ----------------------------------------------------------------------------


@pytest.fixture
async def site(seeded, client, async_client, django_user_model):
    yield await signed_in(seeded, client, async_client, django_user_model)
    for upload in list(uploads._items.values()):
        uploads.remove(upload)


def at(profile, table=""):
    names = {"schema": "tusk_v"} | ({"table": table} if table else {})
    return url("importer:import", profile, **names)


async def send(client, profile, content, table="", name="file.csv"):
    """Upload a file and return the options page and its address."""
    file = SimpleUploadedFile(name, content.encode())
    response = await client.post(at(profile, table), {"file": file})
    assert response.status_code == 302, response.content.decode()
    page = await client.get(response["Location"])
    return response["Location"], page.content.decode()


def fields(page):
    """The form as a browser would send it."""
    data = {n: hidden(page, n) for n in ("shape", "digest")}
    for select in re.finditer(r'<select name="([^"]+)".*?</select>', page, re.S):
        chosen = re.search(r'<option value="([^"]*)"\s+selected', select[0])
        data[select[1]] = chosen[1] if chosen else ""
    for box in re.finditer(r"<input[^>]*>", page):
        name = re.search(r'name="(col\d+-\w+|table|header)"', box[0])
        if not name:
            continue
        value = re.search(r'value="([^"]*)"', box[0])
        if 'type="checkbox"' in box[0]:
            if "checked" in box[0]:
                data[name[1]] = "on"
        elif name[1] != "table" or 'type="hidden"' not in box[0]:
            data[name[1]] = value[1] if value else ""
    return data


@pytest.mark.pg
@pytest.mark.django_db(transaction=True)
async def test_into_an_existing_table(site, seeded):
    client, profile = site
    address, page = await send(client, profile, "NAME,Id,extra\nnew,101,x\n,102,y\n", "items")
    data = fields(page)
    assert (data["col0-target"], data["col1-target"], data["col2-target"]) == ("name", "id", "")
    assert "COPY &quot;tusk_v&quot;.&quot;items&quot; (&quot;name&quot;, &quot;id&quot;)" in page
    done = await client.post(address, {**data, "do": "import"})
    assert done.status_code == 302 and "/table/" in done["Location"]
    rows = await fetch(seeded, "SELECT id, name FROM tusk_v.items WHERE id > 100 ORDER BY id")
    assert rows == [(101, "new"), (102, None)]
    assert "Imported 2 rows into items" in (await client.get(done["Location"])).content.decode()
    # The file is gone, so the same form can't import it twice.
    again = await client.post(address, {**data, "do": "import"})
    assert "no longer here" in again.content.decode()


@pytest.mark.pg
@pytest.mark.django_db(transaction=True)
async def test_into_a_new_table(site, seeded):
    client, profile = site
    content = "Id,Full name,Joined,Code\n1,Ann,2026-01-02,007\n2,,2026-01-03,008\n"
    address, page = await send(client, profile, content, name="Team list.csv")
    data = fields(page)
    assert data["table"] == "team_list"
    assert [data[f"col{i}-type"] for i in range(4)] == ["integer", "text", "date", "text"]
    changed = {**data, "col0-primary_key": "on", "col3-skip": "on"}
    # The statements differ from the ones shown, so they're shown again first.
    page = (await client.post(address, {**changed, "do": "import"})).content.decode()
    assert "Check it again" in page and "PRIMARY KEY (&quot;id&quot;)" in page
    assert not await fetch(seeded, "SELECT 1 FROM pg_class WHERE relname = 'team_list'")
    done = await client.post(address, {**changed, "do": "import", "digest": hidden(page, "digest")})
    assert done.status_code == 302, done.content.decode()
    rows = await fetch(seeded, "SELECT id, full_name, joined::text FROM tusk_v.team_list")
    assert rows == [(1, "Ann", "2026-01-02"), (2, None, "2026-01-03")]


@pytest.mark.pg
@pytest.mark.django_db(transaction=True)
async def test_failures_import_nothing_and_say_where(site, seeded):
    client, profile = site
    address, page = await send(client, profile, "id,v\n1,1\n2,x\n", name="partial.csv")
    data = {**fields(page), "col1-type": "integer"}
    page = (await client.post(address, data)).content.decode()
    data["digest"] = hidden(page, "digest")
    page = (await client.post(address, {**data, "do": "import"})).content.decode()
    assert "Nothing was imported" in page and "Row 2, column v: invalid input syntax" in page
    assert not await fetch(seeded, "SELECT 1 FROM pg_class WHERE relname = 'partial'")
    # The file is still there to try again with.
    page = (await client.post(address, {**data, "col1-type": "text"})).content.decode()
    data |= {"col1-type": "text", "digest": hidden(page, "digest")}
    assert (await client.post(address, {**data, "do": "import"})).status_code == 302

    address, page = await send(client, profile, "id\n1\n", name="partial.csv")
    page = (await client.post(address, {**fields(page), "do": "import"})).content.decode()
    assert "already exists" in page

    address, page = await send(client, profile, "a,b\n1,2\n", name="sneaky.csv")
    bad = {**fields(page), "col0-type": "int); DROP TABLE tusk_v.items; --"}
    page = (await client.post(address, {**bad, "do": "import"})).content.decode()
    assert "a, type:" in page and 'name="digest"' not in page
    assert await fetch(seeded, "SELECT 1 FROM tusk_v.items LIMIT 1")


@pytest.mark.pg
@pytest.mark.django_db(transaction=True)
async def test_changing_the_format_starts_the_columns_again(site):
    client, profile = site
    address, page = await send(client, profile, "a,b;c\n1,2;3\n4,5;6\n")
    data = {**fields(page), "delimiter": ";"}
    assert data["col1-name"] == "b_c"
    page = (await client.post(address, data)).content.decode()
    assert [fields(page)[f"col{i}-name"] for i in range(2)] == ["a_b", "c"]
    page = (await client.post(address, {**fields(page), "encoding": "utf-16"})).content.decode()
    assert "UTF-16" in page and "Try another encoding" in page and "COPY" not in page


@pytest.mark.pg
@pytest.mark.django_db(transaction=True)
async def test_guards(site, settings, django_user_model):
    client, profile = site
    _, page = await send(client, profile, f"id,name\n1,{XSS}\n", "items", name=f"{XSS}.csv")
    assert XSS not in page and "&lt;img" in page
    address, page = await send(client, profile, "id,name\n901,x\n", "items")
    data = {**fields(page), "col0-target": "name", "col1-target": "name"}
    assert "go to name" in (await client.post(address, data)).content.decode()

    assert "into a view" in (await client.get(at(profile, "item_view"))).content.decode()
    assert (await client.get(at(profile, "nope"))).status_code == 404
    assert (await client.get(at(profile))).status_code == 200
    settings.TUSK_IMPORT_MAX_MB = 0
    big = await client.post(at(profile), {"file": SimpleUploadedFile("a.csv", b"x,y")})
    assert "at most 0 MB" in big.content.decode()

    # Production asks for the database's name.
    everything = ConnectionProfile.objects.filter(pk=profile.pk)
    await sync_to_async(everything.update)(is_production=True)
    asked = await client.post(address, {**fields(page), "do": "import", "confirm_db": "wrong"})
    assert "isn&#x27;t the database name" in asked.content.decode()
    # Read-only connections can't import at all.
    await sync_to_async(everything.update)(is_production=False, read_only=True)
    refused = await client.post(address, {**fields(page), "do": "import"})
    assert refused.status_code == 403
    listing = (await client.get(url("browser:schema", profile, schema="tusk_v"))).content.decode()
    assert "Import CSV" not in listing
