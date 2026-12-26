"""The browser views, end to end against every supported Postgres version."""

import json
from urllib.parse import urlencode

import psycopg
import pytest
from asgiref.sync import sync_to_async
from django.urls import reverse
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from tusk.browser.views import WHERE_TOKEN_KEY
from tusk.connections.models import ConnectionProfile
from tusk.core.pg.browse import encode_token
from tusk.core.pg.compose import Ident
from tusk.core.pg.pool import pools, vault

WHERE_TOKEN = "test-where-token"

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

XSS = "<img src=x onerror=alert(1)>"
ODD_TABLE = 'odd/table?name="%s"'
ODD_COLUMN = "<b>col</b>"


@pytest.fixture
async def seeded(target_pg):
    _, url = target_pg
    async with await psycopg.AsyncConnection.connect(url, autocommit=True) as conn:
        await conn.execute("DROP SCHEMA IF EXISTS tusk_v CASCADE")
        await conn.execute(
            """
            CREATE SCHEMA tusk_v;
            CREATE TABLE tusk_v.items (id int PRIMARY KEY, name text, doc jsonb);
            INSERT INTO tusk_v.items
              SELECT g, 'item ' || g, jsonb_build_object('n', g) FROM generate_series(1, 30) g;
            UPDATE tusk_v.items SET name = NULL WHERE id = 2;
            UPDATE tusk_v.items SET name = '' WHERE id = 3;
            CREATE VIEW tusk_v.item_view AS SELECT id, name FROM tusk_v.items;
            CREATE FUNCTION tusk_v.f() RETURNS int LANGUAGE sql AS 'SELECT 1';
            ANALYZE tusk_v.items;
            """
        )
        odd = Ident("tusk_v", ODD_TABLE)
        await conn.execute(
            sql.SQL("CREATE TABLE {} (id int PRIMARY KEY, {} text)").format(odd, Ident(ODD_COLUMN)),
            [],
        )
        await conn.execute(sql.SQL("INSERT INTO {} VALUES (1, %s), (2, '')").format(odd), [XSS])
        yield url
        await conn.execute("DROP SCHEMA IF EXISTS tusk_v CASCADE")
    await pools.close_all()


def make_profile(user, url, **extra):
    parts = conninfo_to_dict(url)
    return ConnectionProfile.objects.create(
        owner=user,
        name=extra.pop("name", "Test server"),
        host=parts.get("host", "localhost"),
        port=int(parts.get("port", 5432)),
        database=parts.get("dbname", "postgres"),
        username=parts.get("user", "postgres"),
        password=parts.get("password", ""),
        sslmode="disable",
        **extra,
    )


@pytest.fixture
async def setup(seeded, client, async_client, django_user_model):
    user = await sync_to_async(django_user_model.objects.create_user)(
        username="jason", password="a-long-test-password-123"
    )
    profile = await sync_to_async(make_profile)(user, seeded)
    # Sign in the way a browser does (the sync login view stamps the session
    # for the timeout middleware), then reuse the cookie.
    assert await sync_to_async(client.login)(username="jason", password="a-long-test-password-123")
    async_client.cookies = client.cookies

    def allow_raw_where():
        session = client.session
        session[WHERE_TOKEN_KEY] = WHERE_TOKEN
        session.save()

    await sync_to_async(allow_raw_where)()
    return async_client, profile, user


def url(name, profile, **params):
    return f"{reverse(name, args=[profile.pk])}?{urlencode(params, doseq=True)}"


def table_url(profile, table="items", **params):
    if "where" in params:  # as the filter form and Tusk's own links do
        params.setdefault("where_token", WHERE_TOKEN)
    return url("browser:table", profile, schema="tusk_v", table=table, **params)


async def test_home_lists_schemas(setup):
    client, profile, _ = setup
    response = await client.get(url("browser:home", profile))
    page = response.content.decode()
    assert response.status_code == 200, (response.status_code, response.get("Location"))
    assert "tusk_v" in page and "public" in page
    assert ">pg_catalog<" not in page


async def test_schema_page_and_sidebar(setup):
    client, profile, _ = setup
    page = (await client.get(url("browser:schema", profile, schema="tusk_v"))).content.decode()
    assert "items" in page and "item_view" in page and "f" in page
    assert "odd/table?name=&quot;%s&quot;" in page
    assert (await client.get(url("browser:schema", profile, schema="nope"))).status_code == 404

    found = (await client.get(url("browser:sidebar", profile, q="ITEM"))).content.decode()
    assert "item_view" in found and "tusk_v." in found
    groups = (await client.get(url("browser:sidebar", profile, schema="tusk_v"))).content.decode()
    assert "Tables" in groups and "Views" in groups

    with_system = await client.get(url("browser:sidebar", profile, system="1"))
    assert "pg_catalog" in with_system.content.decode()
    assert await client.session.aget("tusk_show_system") is True


async def test_table_grid(setup):
    client, profile, _ = setup
    response = await client.get(table_url(profile))
    page = response.content.decode()
    assert response.status_code == 200
    assert ">item 1<" in page and ">item 30<" in page
    assert '<span class="null">NULL</span>' in page
    assert '<span class="empty">empty</span>' in page
    # The exact count loads after the page, so paging never waits on it.
    assert "Counting rows" in page and "Count exactly" not in page and "About 30" not in page
    assert 'hx-trigger="load"' in page and "/table/count/?" in page

    small = (await client.get(table_url(profile, size="50", sort="id", desc="1"))).content.decode()
    assert small.index("item 30") < small.index("item 29")
    assert 'aria-sort="descending"' in small


async def test_hostile_names_are_escaped(setup):
    client, profile, _ = setup
    page = (await client.get(table_url(profile, table=ODD_TABLE))).content.decode()
    assert XSS not in page and "&lt;img src=x onerror=alert(1)&gt;" in page
    assert ODD_COLUMN not in page and "&lt;b&gt;col&lt;/b&gt;" in page
    assert (await client.get(table_url(profile, table="missing"))).status_code == 404


async def test_htmx_returns_only_the_grid(setup):
    client, profile, _ = setup
    response = await client.get(
        table_url(profile, col="id", op="le", val="2"),
        headers={"HX-Request": "true", "HX-Target": "grid-region"},
    )
    page = response.content.decode()
    assert page.lstrip().startswith('<div id="grid-region"')
    assert "Schemas" not in page
    assert "item 1" in page and "item 4" not in page


async def test_keyset_pages(setup):
    client, profile, _ = setup
    first = (await client.get(table_url(profile, size="50"))).content.decode()
    assert 'rel="next"' not in first
    after = encode_token(["10"])
    page = (await client.get(table_url(profile, after=after))).content.decode()
    assert "item 11" in page and ">item 10<" not in page and 'rel="prev"' in page


async def test_bad_filters_show_a_message(setup):
    client, profile, _ = setup
    response = await client.get(table_url(profile, where="id >"))
    assert response.status_code == 200
    page = response.content.decode()
    # Tusk's own parenthesis doesn't leak into the message, the error shows
    # once, and the grid's headers stay so the filter can be fixed in place.
    assert "WHERE clause looks unfinished" in page and 'near ")"' not in page
    assert page.count('role="alert"') == 1 and 'aria-invalid="true"' in page
    assert "Fix the filter above to see rows." in page and "Counting rows" not in page
    response = await client.get(table_url(profile, where="id > > 1"))
    assert "WHERE clause: syntax error" in response.content.decode()
    response = await client.get(table_url(profile, col="id", op="eq", val="abc"))
    assert "invalid input syntax" in response.content.decode()
    response = await client.get(table_url(profile, after="garbage!"))
    assert "out of date" in response.content.decode()


async def test_a_where_clause_from_a_link_does_not_run(setup):
    """A link on another site must not run SQL as the signed-in user."""
    client, profile, _ = setup
    await client.get(table_url(profile, col="id", op="eq", val="5"))
    # Running this would fail, so an "invalid input" error means it ran.
    attack = "'it ran'::int = 1"
    for token in ("", "wrong", "é"):
        response = await client.get(table_url(profile, where=attack, where_token=token))
        page = response.content.decode()
        assert response.status_code == 200
        assert "came from a link" in page and "invalid input" not in page
        # It's shown for checking, and Apply (the form) carries the token.
        assert "&#x27;it ran&#x27;::int = 1</textarea>" in page
        assert f'name="where_token" value="{WHERE_TOKEN}"' in page
        # Links on the held page don't vouch for the clause.
        assert f"where_token={WHERE_TOKEN}" not in page
    ran = await client.get(table_url(profile, where=attack))
    assert "invalid input" in ran.content.decode()

    query = {"schema": "tusk_v", "table": "item_view", "where": attack}
    for name, extra in (
        ("browser:count", {}),
        ("browser:export", {"format": "csv"}),
        ("browser:row", {"position": "0"}),
    ):
        response = await client.get(url(name, profile, **query, **extra))
        assert response.status_code == 400 and "came from a link" in response.content.decode()


async def test_a_held_where_clause_keeps_the_remembered_filters(setup):
    client, profile, _ = setup
    await client.get(table_url(profile, col="id", op="eq", val="5"))
    await client.get(table_url(profile, where="true", where_token=""))
    page = (await client.get(table_url(profile))).content.decode()
    assert 'value="5"' in page and "item 6" not in page


async def test_an_applied_where_clause_pages_and_is_remembered(setup):
    client, profile, _ = setup
    page = (await client.get(table_url(profile, where="id > 5"))).content.decode()
    assert "item 6" in page and ">item 5<" not in page
    assert f"where_token={WHERE_TOKEN}" in page  # sort, count and export links
    page = (await client.get(table_url(profile))).content.decode()
    assert "item 6" in page and ">item 5<" not in page


async def test_filters_are_remembered_per_table(setup):
    client, profile, _ = setup
    await client.get(table_url(profile, col="id", op="eq", val="5"))
    page = (await client.get(table_url(profile))).content.decode()
    assert 'value="5"' in page and "item 6" not in page
    page = (await client.get(table_url(profile, reset="1"))).content.decode()
    assert "item 6" in page


async def test_broken_filters_are_not_remembered(setup):
    client, profile, _ = setup
    await client.get(table_url(profile, col="id", op="eq", val="5"))
    await client.get(table_url(profile, where="nope ="))
    page = (await client.get(table_url(profile))).content.decode()
    assert "nope =" not in page and 'role="alert"' not in page and "item 6" in page


async def test_missing_objects_get_a_page_with_a_way_back(setup):
    client, profile, _ = setup
    response = await client.get(table_url(profile, table="missing"))
    page = response.content.decode()
    assert response.status_code == 404
    assert "<h1>Not found</h1>" in page and "“missing”" in page and "Back to tusk_v" in page


async def test_palette_finds_tables_and_escapes_names(setup):
    client, profile, _ = setup
    page = (await client.get(url("browser:palette", profile, q="odd"))).content.decode()
    assert 'role="option"' in page and "odd/table?name=&quot;%s&quot;" in page
    assert "table=odd/table%3Fname%3D%22%25s%22" in page
    # Functions aren't browsable, so they never show up as destinations.
    assert (
        "tusk_v.</span>f<"
        not in (await client.get(url("browser:palette", profile, q="f"))).content.decode()
    )
    assert (
        'role="option"' not in (await client.get(url("browser:palette", profile))).content.decode()
    )


async def test_pages_carry_the_palette_and_shortcuts(setup):
    client, profile, _ = setup
    page = (await client.get(table_url(profile))).content.decode()
    assert 'id="palette"' in page and 'data-results-url="/c/' in page
    assert 'id="shortcuts"' in page and 'rel="manifest"' in page
    assert "js/grid.js" in page and 'class="sidebar-resizer"' in page


async def test_count_and_row_detail(setup):
    client, profile, _ = setup
    count = await client.get(url("browser:count", profile, schema="tusk_v", table="items"))
    assert count.content.decode().strip() == "30 rows"
    count = await client.get(
        url("browser:count", profile, schema="tusk_v", table="items", col="id", op="lt", val="4")
    )
    assert count.content.decode().strip() == "3 rows match"

    detail = await client.get(
        url("browser:row", profile, schema="tusk_v", table="items", key=encode_token(["7"]))
    )
    page = detail.content.decode()
    assert "item 7" in page and "&quot;n&quot;: 7" in page

    view_row = await client.get(
        url("browser:row", profile, schema="tusk_v", table="item_view", position="0", sort="id")
    )
    assert "item 1" in view_row.content.decode()

    gone = await client.get(
        url("browser:row", profile, schema="tusk_v", table="items", key=encode_token(["999"]))
    )
    assert gone.status_code == 404


async def test_exports(setup):
    client, profile, _ = setup
    export = url("browser:export", profile, schema="tusk_v", table="items", sort="id")
    response = await client.get(export + "&format=csv&col=id&op=lt&val=3")
    assert response["Content-Disposition"] == 'attachment; filename="items.csv"'
    body = b"".join([chunk async for chunk in response.streaming_content]).decode()
    assert body.splitlines() == ["id,name,doc", '1,item 1,"{""n"": 1}"', '2,,"{""n"": 2}"']

    response = await client.get(export + "&format=json")
    data = json.loads(b"".join([c async for c in response.streaming_content]))
    assert len(data) == 30 and data[1]["name"] is None

    response = await client.post(
        export,
        {"format": "sql", "key": [encode_token(["4"]), encode_token(["5"])], "sort": "id"},
    )
    text = b"".join([c async for c in response.streaming_content]).decode()
    assert text.count("INSERT INTO") == 2 and "'item 4'" in text

    bad = await client.get(export + f"&format=csv&where=nope(&where_token={WHERE_TOKEN}")
    assert bad.status_code == 400
    assert (await client.get(export + "&format=xlsx")).status_code == 400


async def test_wrong_password_is_a_readable_error(setup):
    client, profile, _ = setup
    profile.password = "definitely-wrong"
    await profile.asave()
    response = await client.get(url("browser:home", profile))
    assert response.status_code == 502
    assert "password authentication failed" in response.content.decode()
    assert "definitely-wrong" not in response.content.decode()


async def test_ask_every_time_profile(setup):
    client, profile, user = setup
    real = profile.password
    profile.ask_password = True
    profile.password = ""
    await profile.asave()

    target = table_url(profile)
    response = await client.get(target)
    unlock = reverse("connections:unlock", args=[profile.pk])
    assert response.status_code == 302 and response["Location"].startswith(unlock)

    bad = await client.post(unlock, {"password": "nope", "next": target})
    assert bad.status_code == 200 and "password authentication failed" in bad.content.decode()
    assert vault.get(user.pk, profile.pk) is None

    good = await client.post(unlock, {"password": real, "next": target})
    assert good.status_code == 302 and good["Location"] == target
    assert (await client.get(target)).status_code == 200

    await client.post(reverse("connections:disconnect", args=[profile.pk]))
    assert vault.get(user.pk, profile.pk) is None
    assert (await client.get(target)).status_code == 302


async def test_read_only_profile_browses(setup):
    client, profile, _ = setup
    profile.read_only = True
    await profile.asave()
    page = (await client.get(table_url(profile))).content.decode()
    assert "item 1" in page and "Read-only" in page


async def test_switching_databases(setup):
    client, profile, _ = setup
    page = (await client.get(url("browser:home", profile, db="template1"))).content.decode()
    # template1 accepts connections, so it opens, even though it isn't listed.
    assert "template1" in page
    missing = await client.get(url("browser:home", profile, db="no_such_db_tusk"))
    assert missing.status_code == 502 and "does not exist" in missing.content.decode()


async def test_test_connection_endpoint(setup):
    client, profile, _ = setup
    data = {
        "name": "Probe",
        "host": profile.host,
        "port": str(profile.port),
        "database": profile.database,
        "username": profile.username,
        "password": profile.password,
        "sslmode": "disable",
        "colour": "",
    }
    ok = await client.post(reverse("connections:test"), data)
    assert "Connected." in ok.content.decode() and "PostgreSQL" in ok.content.decode()
    saved = await client.post(
        reverse("connections:test_saved", args=[profile.pk]), {**data, "password": ""}
    )
    assert "Connected." in saved.content.decode()
    bad = await client.post(reverse("connections:test"), {**data, "password": "wrong"})
    assert "Couldn't connect" in bad.content.decode()


async def test_slow_count_falls_back_to_the_estimate(setup, settings):
    client, profile, _ = setup
    settings.TUSK_COUNT_TIMEOUT_MS = 1
    slow = "pg_sleep(0.05) IS NOT NULL"
    response = await client.get(
        url(
            "browser:count",
            profile,
            schema="tusk_v",
            table="items",
            where=slow,
            where_token=WHERE_TOKEN,
        )
    )
    assert "Too many rows to count" in response.content.decode()
    # Unfiltered: the planner's estimate stands in.
    response = await client.get(url("browser:count", profile, schema="tusk_v", table="items"))
    text = response.content.decode()
    assert "30 rows" in text  # either the exact count or "About 30 rows"
