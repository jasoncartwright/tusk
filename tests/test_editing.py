"""Row editing views: the grid, the row form, the SQL preview and saving."""

import html
import json

import psycopg
import pytest
from asgiref.sync import sync_to_async

from tusk.core.pg.browse import encode_token

from .test_browser import ODD_COLUMN, ODD_TABLE, XSS, make_profile, seeded, table_url, url

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]
HTMX = {"HX-Request": "true", "HX-Target": "edit-dialog"}

__all__ = ["seeded"]


async def signed_in(seeded, client, async_client, django_user_model, **profile):
    user = await sync_to_async(django_user_model.objects.create_user)(
        username="jason", password="a-long-test-password-123"
    )
    p = await sync_to_async(make_profile)(user, seeded, **profile)
    assert await sync_to_async(client.login)(username="jason", password="a-long-test-password-123")
    async_client.cookies = client.cookies
    return async_client, p


@pytest.fixture
async def editor(seeded, client, async_client, django_user_model):
    return await signed_in(seeded, client, async_client, django_user_model)


def edit_url(profile, table="items"):
    return url("browser:edit", profile, schema="tusk_v", table=table)


def changes(**kwargs):
    return json.dumps(kwargs)


def k(*values):
    return encode_token(list(values))


async def fetch(seeded, query):
    async with await psycopg.AsyncConnection.connect(seeded, autocommit=True) as conn:
        return await (await conn.execute(query)).fetchall()


async def preview(client, profile, data, table="items", htmx=True):
    return await client.post(edit_url(profile, table), data, headers=HTMX if htmx else {})


def hidden(page, name):
    return html.unescape(page.split(f'name="{name}" value="')[1].split('"')[0])


async def test_grid_is_editable_only_where_it_can_be(editor):
    client, profile = editor
    page = (await client.get(table_url(profile))).content.decode()
    assert "data-editable" in page and "data-columns=" in page
    assert f'data-key="{k("1")}"' in page and 'data-c="1"' in page
    assert "Add row" in page and "Delete selected rows" in page and "grid-edit.js" in page
    assert 'id="edit-bar"' in page and "Review and save" in page

    view = (await client.get(table_url(profile, table="item_view"))).content.decode()
    assert "data-editable" not in view and "Add row" not in view and "grid-edit.js" not in view


async def test_read_only_profile_cannot_edit(seeded, client, async_client, django_user_model):
    c, profile = await signed_in(seeded, client, async_client, django_user_model, read_only=True)
    page = (await c.get(table_url(profile))).content.decode()
    assert "data-editable" not in page and "This connection is read-only." in page
    form = await c.get(url("browser:row_form", profile, schema="tusk_v", table="items"))
    assert b"read-only" in form.content
    data = {"step": "save", "changes": changes(delete=[k("1")])}
    refused = await preview(c, profile, data, htmx=False)
    assert refused.status_code == 403
    assert await fetch(seeded, "SELECT count(*) FROM tusk_v.items") == [(30,)]


async def test_review_then_save(editor, seeded):
    client, profile = editor
    data = {
        "changes": changes(
            update=[{"key": k("1"), "set": {"name": "first!"}, "was": {"name": "item 1"}}],
            delete=[k("30")],
        )
    }
    page = (await preview(client, profile, data)).content.decode()
    assert "Review changes" in page
    assert (
        "DELETE FROM &quot;tusk_v&quot;.&quot;items&quot; WHERE &quot;id&quot; = &#x27;30&#x27;;"
        in page
    )
    assert "SET &quot;name&quot; = &#x27;first!&#x27;" in page
    assert 'name="confirm_db"' not in page
    # Nothing has run yet.
    assert await fetch(seeded, "SELECT name FROM tusk_v.items WHERE id = 1") == [("item 1",)]

    save = {"step": "save", "changes": hidden(page, "changes"), "digest": hidden(page, "digest")}
    done = await preview(client, profile, save)
    assert b"1 row updated, 1 row deleted." in done.content
    assert json.loads(done["HX-Trigger"]) == {
        "tusk:saved": {"message": "1 row updated, 1 row deleted."}
    }
    assert await fetch(seeded, "SELECT name FROM tusk_v.items WHERE id = 1") == [("first!",)]
    assert await fetch(seeded, "SELECT count(*) FROM tusk_v.items") == [(29,)]

    # Saving the same change again is a conflict: the row moved on.
    again = (await preview(client, profile, save)).content.decode()
    assert "Nothing was saved." in again and "no longer exists" in again
    assert "Reload the table" in again


async def test_save_needs_the_previewed_digest(editor, seeded):
    client, profile = editor
    data = {
        "step": "save",
        "changes": changes(delete=[k("5")]),
        "digest": "not-what-was-shown",
    }
    page = (await preview(client, profile, data)).content.decode()
    assert "Check again" in page and "DELETE FROM" in page
    assert await fetch(seeded, "SELECT count(*) FROM tusk_v.items WHERE id = 5") == [(1,)]


async def test_production_needs_the_database_name(seeded, client, async_client, django_user_model):
    c, profile = await signed_in(
        seeded, client, async_client, django_user_model, is_production=True
    )
    data = {"changes": changes(delete=[k("7")])}
    page = (await preview(c, profile, data)).content.decode()
    assert "Save to a production server?" in page and 'name="confirm_db"' in page
    save = {"step": "save", "changes": hidden(page, "changes"), "digest": hidden(page, "digest")}
    wrong = await preview(c, profile, {**save, "confirm_db": "nope"})
    assert b"That isn&#x27;t the database name." in wrong.content
    assert await fetch(seeded, "SELECT count(*) FROM tusk_v.items WHERE id = 7") == [(1,)]
    right = await preview(c, profile, {**save, "confirm_db": profile.database})
    assert b"1 row deleted." in right.content
    assert await fetch(seeded, "SELECT count(*) FROM tusk_v.items WHERE id = 7") == [(0,)]


async def test_bad_value_reports_the_error(editor, seeded):
    client, profile = editor
    data = {
        "step": "save",
        "changes": changes(
            update=[{"key": k("2"), "set": {"id": "two"}, "was": {"id": "2"}}],
        ),
    }
    first = (await preview(client, profile, {"changes": data["changes"]})).content.decode()
    data["digest"] = hidden(first, "digest")
    page = (await preview(client, profile, data)).content.decode()
    assert "Nothing was saved." in page and "invalid input syntax" in page
    assert "sql-preview__failed" in page
    bad_json = {"changes": changes(update=[{"key": k("2"), "set": {"doc": "{"}, "was": {}}])}
    page = (await preview(client, profile, bad_json)).content.decode()
    assert "isn&#x27;t valid JSON" in page and 'name="digest"' not in page


async def test_row_form_edit_and_insert(editor, seeded):
    client, profile = editor
    form = await client.get(
        url("browser:row_form", profile, schema="tusk_v", table="items", key=k("2"))
    )
    page = form.content.decode()
    assert "Edit row in items" in page and 'name="form" value="update"' in page
    # Row 2's name is NULL: the form says so and keeps it unless changed.
    assert '<option value="null" selected>NULL</option>' in page

    data = {
        "form": "update",
        "key": k("2"),
        "n0": "id",
        "m0": "value",
        "v0": "2",
        "o0": '"2"',
        "n1": "name",
        "m1": "value",
        "v1": "now named",
        "o1": "null",
        "n2": "doc",
        "m2": "value",
        "v2": '{"n": 2}',
        "o2": '"{\\"n\\": 2}"',
    }
    shown = (await preview(client, profile, data)).content.decode()
    assert shown.count("UPDATE ") == 1 and "&quot;doc&quot; =" not in shown
    assert "SET &quot;name&quot; = &#x27;now named&#x27;" in shown

    # Staged grid edits travel with the form and are saved together.
    data["changes"] = changes(update=[{"key": k("3"), "set": {"name": None}, "was": {"name": ""}}])
    shown = (await preview(client, profile, data)).content.decode()
    assert shown.count("UPDATE ") == 2

    new = await client.get(url("browser:row_form", profile, schema="tusk_v", table="items"))
    assert b"New row in items" in new.content and b'value="default"' in new.content
    insert = {
        "form": "insert",
        "n0": "id",
        "m0": "value",
        "v0": "99",
        "n1": "name",
        "m1": "null",
        "n2": "doc",
        "m2": "default",
    }
    shown = (await preview(client, profile, insert)).content.decode()
    assert (
        "INSERT INTO &quot;tusk_v&quot;.&quot;items&quot; (&quot;id&quot;, &quot;name&quot;) "
        "VALUES (&#x27;99&#x27;, NULL);" in shown
    )
    save = {"step": "save", "changes": hidden(shown, "changes"), "digest": hidden(shown, "digest")}
    assert b"1 row added." in (await preview(client, profile, save)).content
    assert await fetch(seeded, "SELECT name, doc FROM tusk_v.items WHERE id = 99") == [(None, None)]


async def test_no_js_save_redirects_with_a_message(editor, seeded):
    client, profile = editor
    page = await preview(client, profile, {"action": "delete", "key": [k("9")]}, htmx=False)
    body = page.content.decode()
    assert page.status_code == 200 and "<h1" in body and "DELETE FROM" in body
    save = {"step": "save", "changes": hidden(body, "changes"), "digest": hidden(body, "digest")}
    done = await preview(client, profile, save, htmx=False)
    assert done.status_code == 302 and "/table/?" in done["Location"]
    follow = (await client.get(done["Location"])).content.decode()
    assert "1 row deleted." in follow


async def test_hostile_names_and_values_are_escaped(editor):
    client, profile = editor
    page = (await client.get(table_url(profile, table=ODD_TABLE))).content.decode()
    assert XSS not in page and ODD_COLUMN not in page
    columns = html.unescape(page.split('data-columns="')[1].split('"')[0])
    assert json.loads(columns)[1]["name"] == ODD_COLUMN
    data = {
        "changes": changes(
            update=[{"key": k("1"), "set": {ODD_COLUMN: XSS + "2"}, "was": {ODD_COLUMN: XSS}}]
        )
    }
    shown = (await preview(client, profile, data, table=ODD_TABLE)).content.decode()
    assert XSS not in shown and "&lt;img src=x onerror=alert(1)&gt;2" in shown
    form = await client.get(
        url("browser:row_form", profile, schema="tusk_v", table=ODD_TABLE, key=k("1"))
    )
    assert XSS.encode() not in form.content


async def test_views_cannot_be_edited(editor):
    client, profile = editor
    data = {"changes": changes(delete=[k("1")])}
    page = (await preview(client, profile, data, table="item_view")).content.decode()
    assert "can&#x27;t be edited here" in page
