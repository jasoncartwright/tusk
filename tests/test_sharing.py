"""Shared connections: who can use one, who can change it, and what one user
can never reach of another's."""

import re

import psycopg
import pytest
from asgiref.sync import sync_to_async
from django.test import AsyncClient, Client
from django.urls import NoReverseMatch, get_resolver, reverse

from tusk.audit.models import AuditEvent
from tusk.connections import access, services
from tusk.connections.models import ConnectionProfile, ConnectionShare
from tusk.core.pg.editor import EditorKey, EditorSessions, sessions
from tusk.core.pg.pool import pools, vault
from tusk.importer.uploads import uploads
from tusk.sqlrunner.models import QueryHistory, SavedQuery
from tusk.tabs.models import OpenTab

from .test_browser import make_profile
from .test_connections import form_data
from .test_sqlrunner import HTMX, count_items, post_run, seeded, u  # noqa: F401

pytestmark = pytest.mark.django_db(transaction=True)

PASSWORD = "a-long-test-password-123"
READ, WRITE = ConnectionShare.Access.READ, ConnectionShare.Access.WRITE


def share(profile, person, level):
    ConnectionShare.objects.create(profile=profile, user=person, access=level)


@pytest.fixture
def jason(django_user_model):
    return django_user_model.objects.create_user("jason", password=PASSWORD)


@pytest.fixture
def ada(django_user_model):
    return django_user_model.objects.create_user("ada", password=PASSWORD)


@pytest.fixture
def as_jason(jason):
    client = Client()
    assert client.login(username="jason", password=PASSWORD)
    return client


@pytest.fixture
def as_ada(ada):
    client = Client()
    assert client.login(username="ada", password=PASSWORD)
    return client


def open_pools() -> set[int]:
    keys = pools.keys()
    return {key.user_id for key in keys}


def browser(client) -> AsyncClient:
    found = AsyncClient()
    found.cookies = client.cookies
    return found


@pytest.fixture
def profile(jason):
    return ConnectionProfile.objects.create(
        owner=jason, name="Shop", host="db.internal", username="app", password="s3cret-pw"
    )


# --- No server needed -----------------------------------------------------------------


def connection_urls(profile):
    """Every address in Tusk that is about one connection."""
    found = []
    for namespace, (_, resolver) in get_resolver().namespace_dict.items():
        for name in {k for k in resolver.reverse_dict if isinstance(k, str)}:
            if namespace in ("accounts", "users", "audit", "core"):
                continue
            for args in ([profile.pk], [profile.pk, 1]):
                try:
                    found.append(reverse(f"{namespace}:{name}", args=args))
                    break
                except NoReverseMatch:
                    continue
    return found


def test_a_stranger_gets_404_everywhere(as_ada, profile):
    urls = connection_urls(profile)
    assert len(urls) > 25
    for url in urls:
        statuses = {as_ada.get(url).status_code, as_ada.post(url).status_code}
        assert statuses <= {404, 405} and 404 in statuses, url
    assert ConnectionProfile.objects.filter(pk=profile.pk).exists()


@pytest.mark.parametrize("level", [READ, WRITE])
def test_only_the_owner_can_change_a_shared_connection(as_ada, ada, jason, profile, level):
    share(profile, ada, level)
    ada.is_superuser = True  # not even an administrator
    ada.save()
    data = form_data(name="Shop", host="evil.example", password="")
    for name in ("edit", "share", "delete", "test_saved"):
        assert as_ada.post(reverse(f"connections:{name}", args=[profile.pk]), data).status_code == (
            404
        )
    assert as_ada.get(reverse("connections:edit", args=[profile.pk])).status_code == 404
    key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJ0Vn0gqX5M0h1Yk5fF5cX4m2p1o0dY5q3xXkq0aZbcd"
    ConnectionProfile.objects.update(use_ssh=True, ssh_host="bastion", ssh_username="t")
    trust = as_ada.post(reverse("connections:host_key", args=[profile.pk]), {"host_key": key})
    assert trust.status_code == 404
    profile.refresh_from_db()
    assert (profile.host, profile.ssh_host_key, profile.owner) == ("db.internal", "", jason)
    page = as_ada.get("/").content.decode()
    assert "Shared by jason" in page and "s3cret-pw" not in page
    assert "/edit/" not in page and "/share/" not in page and "/delete/" not in page


def test_a_shared_profile_cannot_be_saved_by_its_user(ada, jason, profile):
    share(profile, ada, READ)
    theirs = access.get_usable(ada, profile.pk)
    assert theirs.read_only
    with pytest.raises(RuntimeError):
        theirs.save()
    assert not access.get_usable(jason, profile.pk).read_only
    with pytest.raises(RuntimeError):
        services.password_for(ConnectionProfile(ask_password=True))


def test_share_page(as_jason, ada, profile):
    url = reverse("connections:share", args=[profile.pk])
    vault.put(ada.pk, profile.pk, "typed")
    SavedQuery.objects.create(owner=ada, name="q", sql="select 1", profile=profile)
    as_jason.post(url, {f"user-{ada.pk}": "read"})
    assert ConnectionShare.objects.get().access == READ
    assert "Shared with 1" in as_jason.get("/").content.decode()
    assert 'value="read" selected' in as_jason.get(url).content.decode()
    # Access that changes closes what was open, and going unnamed ends it.
    assert vault.get(ada.pk, profile.pk) is None
    as_jason.post(url, {f"user-{ada.pk}": "nonsense"})
    assert ConnectionShare.objects.count() == 1
    as_jason.post(url, {f"user-{ada.pk}": ""})
    assert not ConnectionShare.objects.exists()
    assert SavedQuery.objects.get().profile is None
    logged = list(AuditEvent.objects.filter(action="connection.shared").order_by("pk"))
    assert [e.detail for e in logged] == ["ada: read-only", "ada: no access"]


def test_nobody_to_share_with_means_no_share_button(as_jason, profile, django_user_model):
    url = reverse("connections:share", args=[profile.pk])
    assert url not in as_jason.get("/").content.decode()
    django_user_model.objects.create_user("ada")
    assert url in as_jason.get("/").content.decode()


def test_editing_forgets_what_everybody_typed(as_jason, jason, ada, profile):
    share(profile, ada, WRITE)
    for person in (jason, ada):
        vault.put(person.pk, profile.pk, "typed")
    edit = reverse("connections:edit", args=[profile.pk])
    assert as_jason.post(edit, form_data(name="Shop")).status_code == 302
    assert vault.get(ada.pk, profile.pk) is None and vault.get(jason.pk, profile.pk) is None


def test_uploads_belong_to_one_user(jason, ada):
    from django.core.files.uploadedfile import SimpleUploadedFile

    upload = uploads.add(jason.pk, SimpleUploadedFile("a.csv", b"a\n1\n"))
    assert uploads.get(ada.pk, upload.token) is None
    uploads.forget(jason.pk)


# --- Against a server ------------------------------------------------------------------


@pytest.fixture
async def shop(seeded, jason, as_jason, ada, as_ada):  # noqa: F811
    return await sync_to_async(make_profile)(jason, seeded, name="Shop"), seeded


@pytest.mark.pg
async def test_read_only_share_refuses_writes(shop, as_ada, as_jason, ada):
    profile, url = shop
    await sync_to_async(share)(profile, ada, READ)
    client = browser(as_ada)
    assert "item 3" in (await post_run(client, profile, "SELECT * FROM tusk_s.items")).text
    escape = (
        "SET default_transaction_read_only = off; BEGIN; SET TRANSACTION READ WRITE; "
        "DELETE FROM tusk_s.items WHERE id = 1; COMMIT"
    )
    for attempt in ("DELETE FROM tusk_s.items WHERE id = 1", escape):
        page = (await post_run(client, profile, attempt)).text
        assert "read-only" in page or "read-write mode" in page
    place = {"schema": "tusk_s", "table": "items"}
    assert (await client.post(u("browser:edit", profile, **place), {})).status_code == 403
    assert (await client.post(u("structure:drop", profile, **place), {})).status_code == 403
    assert (await client.get(u("importer:import", profile, **place))).status_code == 403
    assert await count_items(url) == 20
    # The owner's own access is unchanged, on a connection of its own.
    owner = browser(as_jason)
    await post_run(owner, profile, "DELETE FROM tusk_s.items WHERE id = 1")
    assert await count_items(url) == 19


@pytest.mark.pg
async def test_users_of_one_connection_stay_apart(shop, as_ada, as_jason, ada, jason):
    profile, url = shop
    await sync_to_async(share)(profile, ada, WRITE)
    owner, other = browser(as_jason), browser(as_ada)
    await owner.get(u("sqlrunner:editor", profile), follow=True)
    tab = await OpenTab.objects.aget(owner=jason)
    await post_run(owner, profile, "BEGIN; DELETE FROM tusk_s.items WHERE id = 1", tab=tab.pk)
    entry = await QueryHistory.objects.aget(owner=jason)
    saved = await SavedQuery.objects.acreate(owner=jason, name="Payroll", sql="select 'mine'")

    # The transaction, tab, history and saved query aren't Ada's to see or end.
    await post_run(other, profile, "ROLLBACK", tab=tab.pk)
    await other.post(u("sqlrunner:cancel", profile, tab=tab.pk))
    await other.post(
        reverse("tabs:close", args=[profile.pk, tab.pk]) + f"?db={profile.database}", {}
    )
    assert await OpenTab.objects.filter(pk=tab.pk).aexists()
    states = [s.state for s in sessions._items.values() if s.key.user_id == jason.pk]
    assert states == ["open"]
    missing = await other.get(
        reverse("sqlrunner:history_sql", args=[profile.pk, entry.pk]) + f"?db={profile.database}"
    )
    assert missing.status_code == 404
    page = await other.get(u("sqlrunner:editor", profile, saved=saved.pk), follow=True)
    assert "Payroll" not in page.text and "select &#x27;mine&#x27;" not in page.text
    await other.post(
        reverse("sqlrunner:delete_saved", args=[profile.pk, saved.pk]) + f"?db={profile.database}"
    )
    await other.post(
        u("sqlrunner:save", profile), {"name": "x", "sql": "select 2", "saved_id": saved.pk}
    )
    await saved.arefresh_from_db()
    assert saved.sql == "select 'mine'"
    assert open_pools() == {jason.pk, ada.pk}

    # Disconnecting closes one's own connections only.
    await other.post(reverse("connections:disconnect", args=[profile.pk]))
    assert open_pools() == {jason.pk}
    page = await post_run(owner, profile, "COMMIT", tab=tab.pk)
    assert await count_items(url) == 19


@pytest.mark.pg
async def test_typed_passwords_are_not_shared(shop, as_ada, jason, ada):
    profile, _ = shop
    typed = profile.password
    await ConnectionProfile.objects.filter(pk=profile.pk).aupdate(ask_password=True, password="")
    await sync_to_async(share)(profile, ada, WRITE)
    vault.put(jason.pk, profile.pk, typed)
    client = browser(as_ada)
    response = await client.get(u("browser:home", profile))
    assert response.status_code == 302 and "/unlock/" in response["Location"]
    await client.post(reverse("connections:unlock", args=[profile.pk]), {"password": typed})
    assert (await client.get(u("browser:home", profile))).status_code == 200


@pytest.mark.pg
async def test_losing_access_rolls_back_and_closes(shop, as_ada, as_jason, ada, jason):
    profile, url = shop
    await sync_to_async(share)(profile, ada, WRITE)
    client = browser(as_ada)
    await post_run(client, profile, "BEGIN; DELETE FROM tusk_s.items")
    await client.get(u("browser:home", profile))
    page = reverse("connections:share", args=[profile.pk])
    await browser(as_jason).post(page, {f"user-{ada.pk}": "read"})
    assert not [s for s in sessions._items.values() if s.key.user_id == ada.pk]
    assert ada.pk not in open_pools()
    assert "read-only" in (await post_run(client, profile, "DELETE FROM tusk_s.items")).text
    await browser(as_jason).post(reverse("connections:delete", args=[profile.pk]))
    assert not sessions._items and not open_pools()
    assert (await client.get(u("browser:home", profile))).status_code == 404
    async with await psycopg.AsyncConnection.connect(url, autocommit=True) as conn:
        # Not blocked by a lock that was left behind.
        await conn.execute("SET lock_timeout = '3s'")
        await conn.execute("TRUNCATE tusk_s.items")


@pytest.mark.pg
async def test_what_is_logged(shop, as_jason):
    profile, _ = shop
    client = browser(as_jason)
    place = {"schema": "tusk_s", "table": "items"}
    await client.get(u("browser:table", profile, **place))
    await client.get(u("browser:table", profile, **place))
    await post_run(client, profile, "SELECT 'hunter2'; SELECT nope")
    download = await client.get(u("browser:export", profile, format="csv", **place))
    assert b"".join([c async for c in download.streaming_content])
    query = {"sql": "SELECT 'hunter2'", "format": "csv"}
    download = await client.post(u("sqlrunner:export", profile), query)
    assert b"hunter2" in b"".join([c async for c in download.streaming_content])
    preview = await client.post(
        u("browser:edit", profile, **place), {"form": "insert", "n0": "id", "m0": "value", "v0": 99}
    )
    digest = re.search(r'name="digest" value="([^"]+)"', preview.text)[1]
    await client.post(
        u("browser:edit", profile, **place),
        {"form": "insert", "n0": "id", "m0": "value", "v0": 99, "step": "save", "digest": digest},
    )
    logged = AuditEvent.objects.filter(action__startswith="data.").order_by("pk")
    assert [(e.action, e.detail) async for e in logged] == [
        ("data.opened", ""),
        ("data.sql", "2 statements: SELECT, SELECT (failed)"),
        ("data.exported", "tusk_s.items as CSV"),
        ("data.exported", "Query result as CSV"),
        ("data.edited", "tusk_s.items: 1 row added."),
    ]
    entry = await logged.afirst()
    assert (entry.actor_name, entry.connection, entry.database) == (
        "jason",
        "Shop",
        profile.database,
    )


async def test_nobody_can_push_out_someone_elses_editor():
    manager = EditorSessions(max_sessions=1)
    for user_id, token in ((1, "a"), (2, "b"), (2, "c")):
        await manager.get(EditorKey(user_id, token), 7, "v", "db")
    assert manager.find(EditorKey(1, "a")) and manager.find(EditorKey(2, "c"))
    assert manager.find(EditorKey(2, "b")) is None
