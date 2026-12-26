"""The structure, new table, drop and DDL pages."""

import html
import json
import re

import pytest
from asgiref.sync import sync_to_async
from django.urls import reverse

from .test_browser import ODD_COLUMN, ODD_TABLE, XSS, make_profile, seeded, url
from .test_editing import fetch, hidden, signed_in

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]
HTMX = {"HX-Request": "true", "HX-Target": "structure"}

__all__ = ["seeded"]


@pytest.fixture
async def site(seeded, client, async_client, django_user_model):
    return await signed_in(seeded, client, async_client, django_user_model)


def at(profile, table="items", page="structure"):
    return url(f"structure:{page}", profile, schema="tusk_v", table=table)


async def post(client, address, htmx=True, **data):
    response = await client.post(address, data, headers=HTMX if htmx else {})
    return response, response.content.decode()


async def columns(seeded, table="items"):
    found = await fetch(
        seeded,
        "SELECT attname::text FROM pg_attribute WHERE attrelid = 'tusk_v.items'::regclass "
        "AND attnum > 0 AND NOT attisdropped ORDER BY attnum",
    )
    return [name for (name,) in found]


NEW_COLUMN = {"name": "note", "type": "text", "nullable": "on"}


async def test_pages_render(site):
    client, profile = site
    page = (await client.get(at(profile))).content.decode()
    assert "items_pkey" in page and "PRIMARY KEY (id)" in page and "Add column" in page
    assert 'aria-current="page">Structure</a>' in page and "<h1>items</h1>" in page
    view = (await client.get(at(profile, "item_view"))).content.decode()
    assert "can only be viewed here" in view and "Add column" not in view
    text = (await client.get(at(profile, page="ddl"))).content.decode()
    assert "CREATE TABLE &quot;tusk_v&quot;.&quot;items&quot;" in text
    listed = reverse("structure:object", args=[profile.pk]) + "?schema=tusk_v&kind=function&name="
    assert "CREATE OR REPLACE FUNCTION" in (await client.get(listed + "f")).content.decode()
    assert (await client.get(listed + "g")).status_code == 404
    listing = (await client.get(url("browser:schema", profile, schema="tusk_v"))).content.decode()
    assert "New table" in listing and "kind=function" in listing


async def test_stage_then_apply(site, seeded):
    client, profile = site
    response, dialog = await post(client, at(profile), do="show new-column")
    assert response["HX-Retarget"] == "#structure-dialog" and "Add column" in dialog

    response, bad = await post(
        client, at(profile), do="save new-column", name="note", type="text; DROP TABLE x"
    )
    assert response["HX-Retarget"] == "#structure-dialog" and "Leave the semicolon out." in bad

    response, page = await post(client, at(profile), do="save new-column", **NEW_COLUMN)
    assert response["HX-Trigger"] == "tusk:staged"
    assert "1 change not applied yet" in page
    assert "ADD COLUMN &quot;note&quot; text;" in page
    # Staged only.
    assert await columns(seeded) == ["id", "name", "doc"]

    changes = hidden(page, "changes")
    _, page = await post(client, at(profile), do="drop column doc", changes=changes)
    assert "2 changes not applied yet" in page and "is-dropped" in page
    changes = hidden(page, "changes")
    _, page = await post(client, at(profile), do="cascade 0", changes=changes)
    assert "DROP COLUMN &quot;doc&quot; CASCADE;" in page
    changes, digest = hidden(page, "changes"), hidden(page, "digest")

    _, wrong = await post(client, at(profile), do="apply", changes=changes, digest="nope")
    assert "Check it again" in wrong and await columns(seeded) == ["id", "name", "doc"]

    done, _ = await post(client, at(profile), do="apply", changes=changes, digest=digest)
    assert done["HX-Redirect"] == at(profile) or "table=items" in done["HX-Redirect"]
    assert done["HX-Trigger"] == "tusk:applied"
    assert await columns(seeded) == ["id", "name", "note"]
    assert "2 changes applied to items." in (await client.get(at(profile))).content.decode()


async def test_edit_and_undo_a_column(site):
    client, profile = site
    _, dialog = await post(client, at(profile), do="show column name")
    assert 'value="name"' in dialog and "Edit column name" in dialog
    same = {"name": "name", "type": "text", "nullable": "on", "default": "", "comment": ""}
    _, page = await post(client, at(profile), do="save column name", **same)
    assert "not applied yet" not in page  # nothing differs
    changed = {**same, "name": "title", "default": "'a'"}
    changed.pop("nullable")
    _, page = await post(client, at(profile), do="save column name", **changed)
    shown = html.unescape(page)
    assert 'RENAME COLUMN "name" TO "title";' in shown and "was name" in shown
    assert "SET DEFAULT 'a';" in shown and "SET NOT NULL;" in shown
    changes = hidden(page, "changes")
    assert list(json.loads(changes)["columns"]) == ["name"]
    _, dialog = await post(client, at(profile), do="show column name", changes=changes)
    assert 'value="title"' in dialog
    _, page = await post(client, at(profile), do="undo column name", changes=changes)
    assert "not applied yet" not in page


async def test_failure_keeps_the_staged_changes(site, seeded):
    client, profile = site
    _, page = await post(client, at(profile), do="drop column name")
    changes, digest = hidden(page, "changes"), hidden(page, "digest")
    _, page = await post(client, at(profile), do="apply", changes=changes, digest=digest)
    assert "Nothing was changed." in page and "item_view depends on" in page
    assert "sql-preview__failed" in page and hidden(page, "changes") == changes
    assert "name" in await columns(seeded)


async def test_production_needs_the_database_name(seeded, client, async_client, django_user_model):
    c, profile = await signed_in(
        seeded, client, async_client, django_user_model, is_production=True
    )
    _, page = await post(c, at(profile), do="save new-column", **NEW_COLUMN)
    assert 'name="confirm_db"' in page
    apply = {
        "do": "apply",
        "changes": hidden(page, "changes"),
        "digest": hidden(page, "digest"),
    }
    _, wrong = await post(c, at(profile), **apply, confirm_db="nope")
    assert "That isn&#x27;t the database name." in wrong and "note" not in await columns(seeded)
    await post(c, at(profile), **apply, confirm_db=profile.database)
    assert "note" in await columns(seeded)

    drop = at(profile, page="drop")
    digest = hidden((await c.get(drop)).content.decode(), "digest")
    _, wrong = await post(c, drop, htmx=False, digest=digest)
    assert "That isn&#x27;t the database name." in wrong and await columns(seeded)


async def test_read_only_profile(seeded, client, async_client, django_user_model):
    c, profile = await signed_in(seeded, client, async_client, django_user_model, read_only=True)
    page = (await c.get(at(profile))).content.decode()
    assert "read-only" in page and "Add column" not in page and "Drop table" not in page
    for name in ("structure", "create", "drop"):
        refused, _ = await post(c, at(profile, page=name), htmx=False, do="show table")
        assert refused.status_code == 403
    for name in ("create", "drop"):
        assert (await c.get(at(profile, page=name))).status_code == 403


def new_table(**extra):
    return {
        "name": "made",
        "comment": "",
        "columns-TOTAL_FORMS": "3",
        "columns-INITIAL_FORMS": "3",
        "columns-0-name": "id",
        "columns-0-type": "bigint",
        "columns-0-identity": "on",
        "columns-0-primary_key": "on",
        "columns-1-name": "price",
        "columns-1-type": "numeric(8,2)",
        "columns-1-default": "0",
        "columns-2-primary_key": "on",  # an otherwise blank row is ignored
        **extra,
    }


async def test_create_table(site, seeded):
    client, profile = site
    address = url("structure:create", profile, schema="tusk_v")
    assert "New table in tusk_v" in (await client.get(address)).content.decode()

    _, more = await post(client, address, **new_table(do="add-column"))
    assert 'name="columns-3-name"' in more and 'value="numeric(8,2)"' in more
    assert "errorlist" not in more

    _, bad = await post(client, address, **new_table(**{"columns-1-type": ""}, do="preview"))
    assert "This field is required." in bad and "SQL to run" not in bad

    _, page = await post(client, address, **new_table(do="preview"))
    shown = html.unescape(page)
    assert '"price" numeric(8,2) DEFAULT 0 NOT NULL' in shown and 'PRIMARY KEY ("id")' in shown
    digest = hidden(page, "digest")
    # Edited after the preview: shown again instead of run.
    _, page = await post(
        client, address, **new_table(**{"columns-1-type": "int"}, do="create", digest=digest)
    )
    assert "Check it again" in page
    assert await fetch(seeded, "SELECT to_regclass('tusk_v.made')") == [(None,)]
    done, _ = await post(client, address, **new_table(do="create", digest=digest))
    assert "table=made" in done["HX-Redirect"]
    assert await fetch(seeded, "SELECT count(*) FROM tusk_v.made") == [(0,)]
    _, again = await post(client, address, **new_table(do="create", digest=digest))
    assert "already exists" in again


async def test_drop_table_offers_cascade_only_when_needed(site, seeded):
    client, profile = site
    address = at(profile, page="drop")
    page = (await client.get(address)).content.decode()
    assert "CASCADE" not in page
    _, page = await post(client, address, htmx=False, digest=hidden(page, "digest"))
    assert "wasn&#x27;t dropped" in page and "item_view depends on" in page
    assert "CASCADE;" in page and hidden(page, "cascade") == "1"
    assert await columns(seeded)
    done, _ = await post(client, address, htmx=False, digest=hidden(page, "digest"), cascade="1")
    assert done.status_code == 302 and "/schema/" in done["Location"]
    assert await fetch(seeded, "SELECT to_regclass('tusk_v.item_view')") == [(None,)]


async def test_works_without_javascript(site):
    client, profile = site
    _, page = await post(client, at(profile), htmx=False, do="show new-column")
    assert "<h1>" in page and re.search(r'<dialog id="structure-dialog"[^>]* open', page)
    _, page = await post(client, at(profile), htmx=False, do="save new-column", **NEW_COLUMN)
    assert "<h1>" in page and "1 change not applied yet" in page


async def test_hostile_names_and_junk_actions(site):
    client, profile = site
    page = (await client.get(at(profile, ODD_TABLE))).content.decode()
    assert XSS not in page and ODD_COLUMN not in page
    _, page = await post(client, at(profile, ODD_TABLE), do=f"drop column {ODD_COLUMN}")
    assert f'DROP COLUMN "{ODD_COLUMN}";' in html.unescape(page) and ODD_COLUMN not in page
    ddl = (await client.get(at(profile, ODD_TABLE, "ddl"))).content.decode()
    assert ODD_COLUMN not in ddl and html.escape(ODD_COLUMN) in ddl
    for do in ("", "render", "undo added 5", "cascade x", "show nonsense", "save column nope"):
        response, page = await post(client, at(profile), do=do)
        assert response.status_code == 200
    _, page = await post(client, at(profile), do="apply", changes="{")
    assert "couldn&#x27;t be read" in page


async def test_someone_elses_connection_is_not_found(site, seeded, django_user_model):
    client, _ = site
    other = await sync_to_async(django_user_model.objects.create_user)("other", password="x" * 14)
    theirs = await sync_to_async(make_profile)(other, seeded)
    for name in ("structure", "create", "drop", "ddl", "object"):
        address = reverse(f"structure:{name}", args=[theirs.pk]) + "?schema=tusk_v&table=items"
        assert (await client.get(address)).status_code == 404
