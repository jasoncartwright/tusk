"""Following foreign keys to the row they refer to, and back."""

import html
import re
from urllib.parse import parse_qs, urlsplit

import psycopg
import pytest
from asgiref.sync import sync_to_async
from psycopg import sql

from tusk.browser import links
from tusk.browser.views import FILTERS_KEY, Target
from tusk.connections.models import ConnectionProfile
from tusk.core.pg import catalog
from tusk.core.pg.browse import encode_token
from tusk.core.pg.compose import Ident
from tusk.core.pg.pool import pools

from .test_browser import make_profile, url

needs_pg = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

ODD_PARENT = 'pa"rent %s <b>'
ODD_KEY = 'k"ey %s'


@pytest.fixture
async def shop(target_pg):
    _, conninfo = target_pg
    async with await psycopg.AsyncConnection.connect(conninfo, autocommit=True) as conn:
        await conn.execute("DROP SCHEMA IF EXISTS tusk_fk, tusk_fk2 CASCADE")
        await conn.execute(
            """
            CREATE SCHEMA tusk_fk;
            CREATE SCHEMA tusk_fk2;
            CREATE TABLE tusk_fk2.orgs (id int PRIMARY KEY, name text);
            INSERT INTO tusk_fk2.orgs VALUES (1, 'one'), (2, 'two');
            CREATE TABLE tusk_fk.people (
                id int PRIMARY KEY,
                org_id int REFERENCES tusk_fk2.orgs,
                boss_id int REFERENCES tusk_fk.people
            );
            INSERT INTO tusk_fk.people VALUES (1, 1, NULL), (2, 2, 1), (3, NULL, 1);
            CREATE TABLE tusk_fk.slots (day date, room text, PRIMARY KEY (day, room));
            INSERT INTO tusk_fk.slots VALUES ('2026-01-01', 'a&b'), ('2026-01-02', '');
            CREATE TABLE tusk_fk.bookings (
                id int PRIMARY KEY, day date, room text, person_id int REFERENCES tusk_fk.people,
                CONSTRAINT slot FOREIGN KEY (day, room) REFERENCES tusk_fk.slots
            );
            INSERT INTO tusk_fk.bookings VALUES
              (1, '2026-01-01', 'a&b', 1), (2, '2026-01-02', '', NULL), (3, '2026-01-01', NULL, 2);
            CREATE TABLE tusk_fk.parts (id int, at int, PRIMARY KEY (id, at))
              PARTITION BY RANGE (at);
            CREATE TABLE tusk_fk.parts_1 PARTITION OF tusk_fk.parts FOR VALUES FROM (0) TO (10);
            CREATE TABLE tusk_fk.parts_2 PARTITION OF tusk_fk.parts FOR VALUES FROM (10) TO (20);
            CREATE TABLE tusk_fk.uses (
                id int, at int, FOREIGN KEY (id, at) REFERENCES tusk_fk.parts
            ) PARTITION BY RANGE (at);
            CREATE TABLE tusk_fk.uses_1 PARTITION OF tusk_fk.uses FOR VALUES FROM (0) TO (10);
            """
        )
        parent, key = Ident("tusk_fk", ODD_PARENT), Ident(ODD_KEY)
        for statement in (
            sql.SQL("CREATE TABLE {} ({} text PRIMARY KEY)").format(parent, key),
            sql.SQL("INSERT INTO {} VALUES ('<i>x</i> %s'), ('other')").format(parent),
            sql.SQL("CREATE TABLE tusk_fk.odd (id int PRIMARY KEY, ref text REFERENCES {})").format(
                parent
            ),
        ):
            await conn.execute(sql.SQL(statement.as_string(conn)))
        await conn.execute("INSERT INTO tusk_fk.odd VALUES (1, '<i>x</i> %s')")
        yield conninfo
        await conn.execute("DROP SCHEMA IF EXISTS tusk_fk, tusk_fk2 CASCADE")
    await pools.close_all()


@pytest.fixture
async def site(shop, client, async_client, django_user_model):
    user = await sync_to_async(django_user_model.objects.create_user)(
        username="jason", password="a-long-test-password-123"
    )
    profile = await sync_to_async(make_profile)(user, shop)
    assert await sync_to_async(client.login)(username="jason", password="a-long-test-password-123")
    async_client.cookies = client.cookies
    return async_client, profile


def table_url(profile, table, schema="tusk_fk", **params):
    return url("browser:table", profile, schema=schema, table=table, **params)


async def get(client, address):
    response = await client.get(address)
    page = response.content.decode()
    assert response.status_code == 200, page
    return page


def fk_links(page):
    return [html.unescape(h) for h in re.findall(r'<a class="fk" href="([^"]*)"', page)]


def back_href(page):
    found = re.search(r'<a href="([^"]*)" data-back>', page)
    return html.unescape(found[1]) if found else None


def row_count(page):
    return len(re.findall(r"<tr data-key=", page))


@pytest.mark.pg
async def test_keys_from_the_catalog(shop):
    async with await psycopg.AsyncConnection.connect(shop, autocommit=True) as conn:

        async def rel(name, schema="tusk_fk"):
            return (await catalog.get_relation(conn, schema, name)).oid

        slot, person = await catalog.foreign_keys(conn, await rel("bookings"))
        if slot.name != "slot":
            slot, person = person, slot
        assert (slot.columns, slot.ref_table) == (("day", "room"), "slots")
        assert slot.ref_columns == ("day", "room")
        assert (person.columns, person.ref_columns) == (("person_id",), ("id",))

        into = await catalog.referencing_keys(conn, await rel("people"))
        assert [(k.table, k.columns) for k in into] == [
            ("bookings", ("person_id",)),
            ("people", ("boss_id",)),
        ]
        orgs = await catalog.referencing_keys(conn, await rel("orgs", "tusk_fk2"))
        assert [(k.schema, k.table) for k in orgs] == [("tusk_fk", "people")]

        # One key, not one per partition, from either side.
        (uses,) = await catalog.foreign_keys(conn, await rel("uses"))
        assert uses.ref_table == "parts"
        assert [k.table for k in await catalog.referencing_keys(conn, await rel("parts"))] == [
            "uses"
        ]
        assert "parts" in [
            k.ref_table for k in await catalog.foreign_keys(conn, await rel("uses_1"))
        ]


class TestFollowing:
    pytestmark = needs_pg

    async def test_link_opens_the_referenced_row_and_leads_back(self, site):
        client, profile = site
        page = await get(client, table_url(profile, "people"))
        # Two org_ids and two boss_ids; NULLs refer to nothing.
        assert len(fk_links(page)) == 4
        assert 'aria-label="Go to tusk_fk2.orgs where id = 2"' in page
        assert "References orgs.id" in page

        to_org = next(h for h in fk_links(page) if "orgs" in h and "val=2" in h)
        orgs = await get(client, to_org)
        assert row_count(orgs) == 1 and ">two</td>" in orgs
        assert "Back to tusk_fk.people" in orgs
        assert row_count(await get(client, back_href(orgs))) == 3

    async def test_a_followed_link_is_not_remembered(self, site):
        client, profile = site
        await get(client, table_url(profile, "people", sort="id", desc="1"))
        page = await get(client, table_url(profile, "people"))
        boss = next(h for h in fk_links(page) if "table=people" in h)
        followed = await get(client, boss)
        assert row_count(followed) == 1
        remembered = await client.session.aget(FILTERS_KEY)
        assert list(remembered.values()) == ["sort=id&desc=1"]
        # Back to the same table, sorted as it was.
        assert row_count(await get(client, back_href(followed))) == 3

    async def test_back_restores_a_view_that_was_itself_followed(self, site):
        client, profile = site
        page = await get(client, table_url(profile, "bookings"))
        person = await get(
            client, next(h for h in fk_links(page) if "people" in h and "val=2" in h)
        )
        assert row_count(person) == 1
        org = await get(client, next(h for h in fk_links(person) if "orgs" in h))
        again = back_href(org)
        assert parse_qs(urlsplit(again).query)["val"] == ["2"]
        assert row_count(await get(client, again)) == 1

    async def test_back_keeps_the_page(self, site):
        client, profile = site
        after = encode_token(["1"])
        page = await get(client, table_url(profile, "people", after=after))
        org = await get(client, next(h for h in fk_links(page) if "orgs" in h))
        assert parse_qs(urlsplit(back_href(org)).query)["after"] == [after]

    async def test_composite_key_filters_on_every_column(self, site):
        client, profile = site
        page = await get(client, table_url(profile, "bookings"))
        slots = [h for h in fk_links(page) if "table=slots" in h]
        # Row 1 only, once per column. Row 2's key has an empty value and row
        # 3's has a NULL.
        assert len(slots) == 2 and len(set(slots)) == 1
        query = parse_qs(urlsplit(slots[0]).query)
        assert query["col"] == ["day", "room"] and query["val"] == ["2026-01-01", "a&b"]
        assert row_count(await get(client, slots[0])) == 1

    async def test_row_details_link_both_ways(self, site):
        client, profile = site
        page = await get(client, table_url(profile, "people"))
        detail = html.unescape(re.search(r'hx-get="([^"]*/table/row/\?[^"]*)"', page)[1])
        body = await get(client, detail)
        assert "Go to tusk_fk2.orgs" in body
        assert "Rows that refer to this one" in body
        reports = re.search(r'<li><a href="([^"]*)">people</a>', body)[1]
        listed = await get(client, html.unescape(reports))
        assert row_count(listed) == 2 and "Back to people" in listed

    async def test_hostile_names_and_values(self, site):
        client, profile = site
        page = await get(client, table_url(profile, "odd"))
        assert "<i>x</i>" not in page and "%s <b>" not in page
        (link,) = fk_links(page)
        parent = await get(client, link)
        assert row_count(parent) == 1 and "<i>x</i>" not in parent

    async def test_sorting_keeps_the_way_back_and_clear_drops_it(self, site):
        client, profile = site
        page = await get(client, table_url(profile, "people"))
        orgs = await get(client, next(h for h in fk_links(page) if "orgs" in h))
        sort = html.unescape(re.search(r'class="sort-link" href="([^"]*)"', orgs)[1])
        assert links.FROM in parse_qs(urlsplit(sort).query)
        clear = html.unescape(re.search(r'href="([^"]*reset=1[^"]*)"', orgs)[1])
        assert links.FROM not in parse_qs(urlsplit(clear).query)
        assert back_href(await get(client, clear)) is None

    async def test_links_never_carry_raw_sql(self, site):
        client, profile = site
        page = await get(client, table_url(profile, "people"))
        token = re.search(r'name="where_token" value="([^"]*)"', page)[1]
        page = await get(
            client, table_url(profile, "people", where="org_id = 2", where_token=token)
        )
        assert row_count(page) == 1
        for link in fk_links(page):
            assert not {"where", "where_token"} & parse_qs(urlsplit(link).query).keys()
        org = await get(client, next(h for h in fk_links(page) if "orgs" in h))
        assert "where" not in parse_qs(urlsplit(back_href(org)).query)
        # Even so, the way back shows the same rows: the session has the clause.
        assert row_count(await get(client, back_href(org))) == 1


class TestBackToken:
    target = Target(ConnectionProfile(pk=1, database="app"), "app", "public", "orgs")

    def test_a_forged_token_cannot_smuggle_sql(self):
        token = encode_token(
            ["public", "people", "where=evil()&where_token=x&col=id&val=1&size=50"]
        )
        query = parse_qs(urlsplit(links.back(self.target, token).url).query)
        assert query.keys() == {"db", "schema", "table", "col", "val", "size"}

    @pytest.mark.parametrize(
        "token",
        [
            "",
            "nonsense",
            encode_token(["a", "b"]),
            encode_token(["", "t", ""]),
            "WyJcdWQ4MDAiLCJ0IiwiIl0",  # ["\\ud800","t",""], a lone surrogate
        ],
    )
    def test_unusable_tokens_give_no_link(self, token):
        assert links.back(self.target, token) is None

    def test_the_link_stays_on_this_connection(self):
        token = encode_token(["//evil.example", "https://evil.example", ""])
        assert links.back(self.target, token).url.startswith("/")
