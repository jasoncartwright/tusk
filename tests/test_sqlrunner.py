"""The query editor views, end to end against every supported Postgres version."""

import json
from urllib.parse import urlencode

import psycopg
import pytest
from asgiref.sync import sync_to_async
from django.urls import reverse

from tusk.core.pg.editor import sessions
from tusk.core.pg.pool import pools
from tusk.sqlrunner.models import QueryHistory, SavedQuery

from .test_browser import make_profile

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

XSS = "<img src=x onerror=alert(1)>"
HTMX = {"HX-Request": "true", "HX-Target": "results"}


@pytest.fixture
async def seeded(target_pg):
    _, url = target_pg
    async with await psycopg.AsyncConnection.connect(url, autocommit=True) as conn:
        await conn.execute("DROP SCHEMA IF EXISTS tusk_s CASCADE")
        await conn.execute(
            """
            CREATE SCHEMA tusk_s;
            CREATE TABLE tusk_s.items (id int PRIMARY KEY, name text);
            INSERT INTO tusk_s.items SELECT g, 'item ' || g FROM generate_series(1, 20) g;
            """
        )
        yield url
        await conn.execute("DROP SCHEMA IF EXISTS tusk_s CASCADE")
    await sessions.close_all()
    await pools.close_all()


async def _client(client, async_client, django_user_model, url, **profile):
    user = await sync_to_async(django_user_model.objects.create_user)(
        username="jason", password="a-long-test-password-123"
    )
    p = await sync_to_async(make_profile)(user, url, **profile)
    assert await sync_to_async(client.login)(username="jason", password="a-long-test-password-123")
    async_client.cookies = client.cookies
    return async_client, p, user


@pytest.fixture
async def setup(seeded, client, async_client, django_user_model):
    return await _client(client, async_client, django_user_model, seeded)


def u(name, profile, **params):
    params.setdefault("db", profile.database)
    return f"{reverse(name, args=[profile.pk])}?{urlencode(params)}"


async def post_run(client, profile, sql_text, *, htmx=True, tab=0, **fields):
    data = {"sql": sql_text, "mode": "run", **fields}
    headers = HTMX if htmx else {}
    return await client.post(u("sqlrunner:run", profile, tab=tab), data, headers=headers)


async def count_items(url, where="true"):
    async with await psycopg.AsyncConnection.connect(url, autocommit=True) as conn:
        cur = await conn.execute(f"SELECT count(*) FROM tusk_s.items WHERE {where}")  # noqa: S608
        return (await cur.fetchone())[0]


async def test_editor_page(setup):
    client, profile, _ = setup
    response = await client.get(u("sqlrunner:editor", profile), follow=True)
    page = response.content.decode()
    assert response.status_code == 200
    assert "<h1>SQL editor</h1>" in page
    assert 'id="sql"' in page and "vendor/codemirror.js" in page
    assert page.count("<h1") == 1
    assert "vendor/sql-formatter.js" in page and "data-format " in page
    # The toolbar's view switch links to the editor and marks it current.
    assert 'class="mode-switch__item"' in page and 'aria-current="page">SQL editor' in page


async def test_editor_opens_with_a_table_query(setup):
    client, profile, _ = setup
    page = (
        await client.get(
            u("sqlrunner:editor", profile, schema="tusk_s", table='we"ird'), follow=True
        )
    ).content.decode()
    assert "SELECT *\nFROM &quot;tusk_s&quot;.&quot;we&quot;&quot;ird&quot;\nLIMIT 100;" in page


async def test_editor_requires_login(seeded, async_client, client, django_user_model):
    c, profile, _ = await _client(client, async_client, django_user_model, seeded)
    c.cookies.clear()
    response = await c.get(u("sqlrunner:editor", profile))
    assert response.status_code == 302 and "/accounts/login/" in response["Location"]


async def test_run_renders_results_escaped(setup):
    client, profile, _ = setup
    response = await post_run(client, profile, f"select '{XSS}' as \"{XSS}\", null as n, '' as e")
    page = response.content.decode()
    assert response.status_code == 200
    assert XSS not in page and "&lt;img src=x onerror=alert(1)&gt;" in page
    assert '<span class="null">NULL</span>' in page and '<span class="empty">empty</span>' in page
    assert 'id="txn-status"' in page and 'hx-swap-oob="true"' in page
    assert response["HX-Trigger"] == "tusk:history"


async def test_run_without_javascript_renders_the_whole_page(setup):
    client, profile, _ = setup
    response = await post_run(
        client, profile, "select name from tusk_s.items where id = 1;\r\nselect 2", htmx=False
    )
    page = response.content.decode()
    assert response.status_code == 200
    assert "<h1>SQL editor</h1>" in page and "item 1" in page and "2 statements" in page
    # The script stays in the textarea.
    assert "select name from tusk_s.items where id = 1;\nselect 2</textarea>" in page


async def test_offset_points_errors_at_the_editor_text(setup):
    client, profile, _ = setup
    response = await post_run(client, profile, "select nme from tusk_s.items", offset="40")
    page = response.content.decode()
    assert 'data-error-offset="47"' in page and "nme" in page


async def test_transaction_stays_open_between_requests(setup, seeded):
    client, profile, _ = setup
    editor = await client.get(u("sqlrunner:editor", profile), follow=True)
    tab = editor.context["tab"].pk
    page = (
        await post_run(client, profile, "begin; delete from tusk_s.items where id = 1", tab=tab)
    ).content
    assert b"Transaction open" in page
    assert await count_items(seeded, "id = 1") == 1  # not committed yet
    editor = (await client.get(u("sqlrunner:editor", profile, tab=tab))).content.decode()
    assert "Transaction open" in editor and 'value="COMMIT"' in editor
    page = (await post_run(client, profile, "COMMIT", tab=tab)).content
    assert b"Transaction open" not in page
    assert await count_items(seeded, "id = 1") == 0


async def test_dangerous_statements_ask_first(setup, seeded):
    client, profile, _ = setup
    response = await post_run(client, profile, "delete from tusk_s.items")
    page = response.content.decode()
    assert "Run this?" in page and "deletes every row" in page and "<dialog" in page
    assert await count_items(seeded) == 20
    digest = page.split('name="confirm" value="')[1].split('"')[0]
    # A confirmation is for this exact text only.
    other = await post_run(client, profile, "delete from tusk_s.items where id > 0", confirm="x")
    assert b"deletes every row" not in other.content
    assert await count_items(seeded) == 0
    await post_run(client, profile, "insert into tusk_s.items values (1, 'back')")
    stale = await post_run(client, profile, "truncate tusk_s.items", confirm=digest)
    assert b"Run this?" in stale.content and b"empties tables" in stale.content
    ok = await post_run(client, profile, "delete from tusk_s.items", confirm=digest)
    assert b"DELETE 1" in ok.content


async def test_production_needs_the_database_name(seeded, client, async_client, django_user_model):
    c, profile, _ = await _client(
        client, async_client, django_user_model, seeded, is_production=True
    )
    reads = await post_run(c, profile, "select count(*) from tusk_s.items")
    assert b"Run this on" not in reads.content and b"SELECT 1" in reads.content
    write = "update tusk_s.items set name = 'x' where id = 1"
    page = (await post_run(c, profile, write)).content.decode()
    assert "Run this on a production server?" in page and 'name="confirm_db"' in page
    digest = page.split('name="confirm" value="')[1].split('"')[0]
    wrong = await post_run(c, profile, write, confirm=digest, confirm_db="nope")
    assert b"That isn&#x27;t the database name." in wrong.content
    assert await count_items(seeded, "name = 'x'") == 0
    right = await post_run(c, profile, write, confirm=digest, confirm_db=profile.database)
    assert b"UPDATE 1" in right.content
    assert await count_items(seeded, "name = 'x'") == 1


async def test_read_only_profile_refuses_writes(seeded, client, async_client, django_user_model):
    c, profile, _ = await _client(client, async_client, django_user_model, seeded, read_only=True)
    page = (
        await post_run(
            c, profile, "set default_transaction_read_only = off; delete from tusk_s.items"
        )
    ).content.decode()
    # No confirmation: Postgres itself refuses.
    assert "Run this?" not in page and "read-only transaction" in page
    assert await count_items(seeded) == 20


async def test_explain(setup):
    client, profile, _ = setup
    page = (
        await post_run(client, profile, "select * from tusk_s.items where id = 3", mode="explain")
    ).content.decode()
    assert "plan-tree" in page and "items" in page and "Plan as text" in page
    page = (await post_run(client, profile, "select 1; select 2", mode="explain")).content
    assert b"one statement at a time" in page
    page = (
        await post_run(client, profile, "delete from tusk_s.items", mode="analyze")
    ).content.decode()
    assert "rolled back" in page and "Execution" in page


async def test_history_is_recorded_redacted_and_searchable(setup):
    client, profile, user = setup
    await post_run(client, profile, "select 1 as one")
    await post_run(client, profile, "select 1/0")
    await post_run(client, profile, "alter role nobody_here password 'hunter2'")
    entries = [h async for h in QueryHistory.objects.filter(owner=user).order_by("pk")]
    assert [e.status for e in entries] == ["ok", "error", "error"]
    assert "hunter2" not in entries[2].sql and "'********'" in entries[2].sql
    panel = (await client.get(u("sqlrunner:history", profile, q="1/0"))).content.decode()
    assert "select 1/0" in panel and "select 1 as one" not in panel
    loaded = await client.get(
        reverse("sqlrunner:history_sql", args=[profile.pk, entries[0].pk])
        + f"?db={profile.database}"
    )
    assert json.loads(loaded.content) == {"sql": "select 1 as one"}
    page = (
        await client.get(u("sqlrunner:editor", profile, history=entries[0].pk), follow=True)
    ).content
    assert b"select 1 as one</textarea>" in page


async def test_history_can_be_turned_off(setup, settings):
    settings.TUSK_HISTORY_DAYS = 0
    client, profile, user = setup
    await post_run(client, profile, "select 1")
    assert not await QueryHistory.objects.filter(owner=user).aexists()
    panel = (await client.get(u("sqlrunner:editor", profile), follow=True)).content
    assert b"History is turned off" in panel


async def test_history_is_capped_per_connection(setup, settings):
    settings.TUSK_HISTORY_MAX_ENTRIES = 3
    client, profile, user = setup
    for n in range(5):
        await post_run(client, profile, f"select {n}")
    kept = [h.sql async for h in QueryHistory.objects.filter(owner=user).order_by("pk")]
    assert kept == ["select 2", "select 3", "select 4"]


async def test_saved_queries(setup):
    client, profile, user = setup
    save = u("sqlrunner:save", profile)
    missing = await client.post(save, {"name": "", "sql": "select 1"}, headers=HTMX)
    assert b"Give the query a name." in missing.content
    response = await client.post(
        save,
        {"name": f"Items {XSS}", "sql": "select * from tusk_s.items", "tag": "1"},
        headers=HTMX,
    )
    page = response.content.decode()
    assert XSS not in page and "Items &lt;img" in page and "Saved “Items" in page
    saved = await SavedQuery.objects.aget(owner=user)
    assert saved.profile_id == profile.pk
    assert f'value="{saved.pk}" hx-swap-oob="true"' in page

    # Saving again with the id updates it; "as new" makes a copy.
    await client.post(
        save, {"name": "Items", "sql": "select 2", "saved_id": saved.pk}, headers=HTMX
    )
    await saved.arefresh_from_db()
    assert (saved.name, saved.sql, saved.profile_id) == ("Items", "select 2", None)
    dup = await client.post(save, {"name": "Items", "sql": "select 3"}, headers=HTMX)
    assert b"already have a saved query with that name" in dup.content

    # It shows in the browser sidebar (untagged queries show everywhere).
    home = (await client.get(u("browser:home", profile))).content.decode()
    assert "Saved queries" in home and f"saved={saved.pk}" in home
    page = (
        await client.get(u("sqlrunner:editor", profile, saved=saved.pk), follow=True)
    ).content.decode()
    assert "select 2</textarea>" in page and "Save changes to “Items”" in page

    await client.post(
        reverse("sqlrunner:delete_saved", args=[profile.pk, saved.pk]) + "?db=postgres",
        headers=HTMX,
    )
    assert not await SavedQuery.objects.filter(pk=saved.pk).aexists()


async def test_saved_queries_belong_to_their_owner(setup, django_user_model):
    client, profile, _ = setup
    other = await sync_to_async(django_user_model.objects.create_user)(username="other")
    theirs = await SavedQuery.objects.acreate(owner=other, name="Theirs", sql="select 'secret'")
    await client.post(
        reverse("sqlrunner:delete_saved", args=[profile.pk, theirs.pk]) + "?db=postgres"
    )
    assert await SavedQuery.objects.filter(pk=theirs.pk).aexists()
    page = (await client.get(u("sqlrunner:editor", profile, saved=theirs.pk), follow=True)).content
    assert b"secret" not in page


async def test_completions(setup):
    client, profile, _ = setup
    response = await client.get(u("sqlrunner:completions", profile))
    data = json.loads(response.content)
    assert data["schemas"]["tusk_s"]["items"] == ["id", "name"]
    assert data["defaultSchema"] == "public" and "pg_catalog" not in data["schemas"]


async def test_export_download(setup):
    client, profile, _ = setup
    url = u("sqlrunner:export", profile)
    response = await client.post(
        url, {"sql": "select id, name from tusk_s.items order by id", "format": "csv"}
    )
    body = b"".join([chunk async for chunk in response.streaming_content]).decode()
    assert response["Content-Disposition"].startswith("attachment")
    assert body.splitlines()[:2] == ["id,name", "1,item 1"] and len(body.splitlines()) == 21
    bad = await client.post(url, {"sql": "select nope", "format": "csv"})
    assert bad.status_code == 400 and b"nope" in bad.content
    write = await client.post(url, {"sql": "delete from tusk_s.items", "format": "csv"})
    assert write.status_code == 400


async def test_cancel_endpoint(setup):
    client, profile, _ = setup
    response = await client.post(u("sqlrunner:cancel", profile), headers=HTMX)
    assert response.status_code == 204


async def test_disconnect_closes_editor_sessions(setup):
    client, profile, _ = setup
    await post_run(client, profile, "begin")
    assert any(s.profile_id == profile.pk for s in sessions._items.values())
    await client.post(reverse("connections:disconnect", args=[profile.pk]))
    assert not any(s.profile_id == profile.pk for s in sessions._items.values())


async def test_nothing_to_run(setup):
    client, profile, _ = setup
    page = (await post_run(client, profile, "  -- just a comment\n")).content
    assert b"There&#x27;s nothing to run." in page


async def test_a_long_query_can_be_cancelled(setup):
    """The phase 3 gate: cancel a running query from a second request."""
    import asyncio

    client, profile, _ = setup
    # The page names this tab's connection.
    tab = (await client.get(u("sqlrunner:editor", profile), follow=True)).context["tab"].pk
    run = asyncio.ensure_future(post_run(client, profile, "select pg_sleep(30); select 2", tab=tab))
    for _ in range(100):
        await asyncio.sleep(0.05)
        if any(s.running for s in sessions._items.values()):
            break
    await asyncio.sleep(0.2)
    cancel = await client.post(u("sqlrunner:cancel", profile, tab=tab), headers=HTMX)
    assert cancel.status_code == 204
    page = (await asyncio.wait_for(run, timeout=10)).content.decode()
    assert "The query was cancelled." in page and "1 not run" in page
    # The editor carries on afterwards.
    assert b"SELECT 1" in (await post_run(client, profile, "select 1")).content
