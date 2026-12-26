"""Open tabs: tables and queries kept per connection and database."""

import re

import psycopg
import pytest
from asgiref.sync import sync_to_async
from django.urls import reverse

from tusk.core.pg.editor import sessions
from tusk.sqlrunner.models import SavedQuery
from tusk.tabs.models import OpenTab

from .test_sqlrunner import HTMX, seeded, u  # noqa: F401
from .test_sqlrunner import setup as editor_setup  # noqa: F401

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
async def setup(editor_setup, seeded):  # noqa: F811
    async with await psycopg.AsyncConnection.connect(seeded, autocommit=True) as conn:
        await conn.execute('CREATE TABLE tusk_s."we""ird" (id int PRIMARY KEY)')
    return editor_setup


async def titles(user):
    return [t.title async for t in OpenTab.objects.filter(owner=user).select_related("saved")]


async def open_new(client, profile, **params):
    response = await client.get(u("sqlrunner:editor", profile, **(params or {"new": 1})))
    assert response.status_code == 302
    return int(re.search(r"tab=(\d+)", response["Location"])[1])


async def close(client, profile, tab_id, *, current="", htmx=True):
    url = reverse("tabs:close", args=[profile.pk, tab_id]) + f"?db={profile.database}"
    return await client.post(url, {"current": current}, headers=HTMX if htmx else {})


async def test_looking_at_a_table_opens_one_tab(setup):
    client, profile, user = setup
    items = u("browser:table", profile, schema="tusk_s", table="items")
    for _ in range(2):
        page = (await client.get(items)).content.decode()
    await client.get(items, headers=HTMX)
    assert await titles(user) == ["items"]
    assert 'aria-label="Open tabs"' in page and page.count('class="open-tab ') == 1
    # A table that doesn't exist leaves no tab behind.
    missing = await client.get(u("browser:table", profile, schema="tusk_s", table="nope"))
    assert missing.status_code == 404
    assert await titles(user) == ["items"]


async def test_hostile_names_are_escaped(setup):
    client, profile, user = setup
    await client.get(u("browser:table", profile, schema="tusk_s", table='we"ird'))
    saved = await SavedQuery.objects.acreate(owner=user, name="<img src=x>", sql="select 1")
    page = (
        await client.get(u("sqlrunner:editor", profile, saved=saved.pk), follow=True)
    ).content.decode()
    assert "<img src=x>" not in page and "Close &lt;img src=x&gt;" in page
    assert "Close we&quot;ird" in page


async def test_old_table_tabs_make_room(setup, monkeypatch):
    client, profile, user = setup
    monkeypatch.setattr("tusk.tabs.services.MAX_TABLES", 1)
    query = await open_new(client, profile)
    await client.get(u("browser:table", profile, schema="tusk_s", table="items"))
    await client.get(u("browser:table", profile, schema="tusk_s", table='we"ird'))
    assert await titles(user) == ["Query 1", 'we"ird']
    assert await OpenTab.objects.filter(pk=query).aexists()


async def test_query_tabs(setup):
    client, profile, user = setup
    first, second = await open_new(client, profile), await open_new(client, profile)
    assert first != second and await titles(user) == ["Query 1", "Query 2"]
    # The plain address returns to the last one used, and reloading opens nothing.
    await client.get(u("sqlrunner:editor", profile, tab=first))
    assert await open_new(client, profile, db=profile.database) == first
    # A number is reused once its tab is closed.
    await close(client, profile, first)
    await open_new(client, profile)
    assert sorted(await titles(user)) == ["Query 1", "Query 2"]
    # The same saved query or table query goes back to its own tab.
    saved = await SavedQuery.objects.acreate(owner=user, name="Mine", sql="select 5")
    a = await open_new(client, profile, saved=saved.pk)
    assert await open_new(client, profile, saved=saved.pk) == a
    b = await open_new(client, profile, schema="tusk_s", table="items")
    assert await open_new(client, profile, schema="tusk_s", table="items") == b


async def test_a_transaction_stays_in_its_tab(setup):
    client, profile, _ = setup
    first, second = await open_new(client, profile), await open_new(client, profile)
    run = {"mode": "run"}
    page = await client.post(
        u("sqlrunner:run", profile, tab=first), {"sql": "begin", **run}, headers=HTMX
    )
    assert b"data-transaction" in page.content
    page = await client.post(
        u("sqlrunner:run", profile, tab=second),
        {"sql": "select now() = statement_timestamp() as outside", **run},
        headers=HTMX,
    )
    assert b"outside" in page.content
    before = len(sessions._items)
    # Closing the tab closes its connection, and leaves the other alone.
    await close(client, profile, first, current=second)
    assert len(sessions._items) == before - 1
    page = (await client.get(u("sqlrunner:editor", profile, tab=second))).content
    assert b"data-transaction>" not in page


async def test_closing(setup):
    client, profile, user = setup
    first, second = await open_new(client, profile), await open_new(client, profile)
    # Another tab: the strip comes back, still marking the current one.
    page = (await close(client, profile, first, current=second)).content.decode()
    assert "Query 1" not in page and 'aria-current="page"' in page
    # The current one: on to a neighbour, then home.
    third = await open_new(client, profile)
    response = await close(client, profile, third, current=third)
    assert response["HX-Redirect"].endswith(f"tab={second}")
    response = await close(client, profile, second, current=second, htmx=False)
    assert response.status_code == 302 and "tab=" not in response["Location"]
    assert await titles(user) == []
    url = reverse("tabs:close", args=[profile.pk, second])
    assert (await client.get(url)).status_code == 405


async def test_saving_names_the_tab(setup):
    client, profile, user = setup
    tab = await open_new(client, profile)
    response = await client.post(
        u("sqlrunner:save", profile, tab=tab), {"name": "Totals", "sql": "select 9"}, headers=HTMX
    )
    assert response["HX-Trigger"] == "tusk:query-saved"
    assert b'id="open-tabs"' in response.content
    assert await titles(user) == ["Totals"]
    page = (await client.get(u("sqlrunner:editor", profile, tab=tab))).content
    assert b"select 9</textarea>" in page


async def test_tabs_belong_to_their_owner(setup, django_user_model):
    client, profile, _ = setup
    other = await sync_to_async(django_user_model.objects.create_user)(username="other")
    theirs = await OpenTab.objects.acreate(
        owner=other,
        profile=profile,
        database=profile.database,
        kind="query",
        number=1,
        sql="select 'secret'",
    )
    page = (await client.get(u("sqlrunner:editor", profile, tab=theirs.pk), follow=True)).content
    assert b"secret" not in page
    await close(client, profile, theirs.pk)
    assert await OpenTab.objects.filter(pk=theirs.pk).aexists()
