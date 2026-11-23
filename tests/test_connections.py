"""Saved connection profiles: forms, ownership and secret handling."""

import pytest
from django.db import connection
from django.urls import reverse

from tusk.connections.models import ConnectionProfile
from tusk.core.pg.pool import vault

pytestmark = pytest.mark.django_db

SECRET = "s3cret-db-pässword"


def form_data(**overrides):
    data = {
        "name": "Local",
        "url": "",
        "host": "db.internal",
        "port": "5433",
        "database": "app",
        "username": "app_user",
        "password": SECRET,
        "sslmode": "require",
        "colour": "blue",
        "notes": "",
    }
    data.update(overrides)
    return {k: v for k, v in data.items() if v is not None}


@pytest.fixture
def profile(user):
    return ConnectionProfile.objects.create(
        owner=user,
        name="Saved",
        host="db.internal",
        port=5432,
        database="app",
        username="app_user",
        password=SECRET,
    )


def raw_password(pk):
    with connection.cursor() as cur:
        cur.execute("SELECT password FROM connections_connectionprofile WHERE id = %s", [pk])
        return cur.fetchone()[0]


def test_pages_require_login(client, profile):
    for url in (
        reverse("connections:list"),
        reverse("connections:create"),
        reverse("connections:edit", args=[profile.pk]),
        reverse("browser:home", args=[profile.pk]),
    ):
        response = client.get(url)
        assert response.status_code == 302 and "/accounts/login/" in response["Location"]


def test_create_encrypts_password_and_never_renders_it(signed_in, user):
    response = signed_in.post(reverse("connections:create"), form_data())
    assert response.status_code == 302
    profile = ConnectionProfile.objects.get(owner=user)
    assert (profile.host, profile.port, profile.database) == ("db.internal", 5433, "app")
    assert profile.password == SECRET
    assert raw_password(profile.pk).startswith("tusk1$")
    assert SECRET not in raw_password(profile.pk)

    page = signed_in.get(reverse("connections:edit", args=[profile.pk])).content.decode()
    assert SECRET not in page
    assert "A password is saved" in page
    assert SECRET not in signed_in.get(reverse("connections:list")).content.decode()


def test_url_fills_blank_fields_and_typed_fields_win(signed_in, user):
    data = form_data(
        url="postgresql://url_user:url%20pw@url-host:6543/url_db?sslmode=verify-full",
        host="",
        port="",
        database="",
        username="typed_user",
        password="",
        sslmode="prefer",
    )
    assert signed_in.post(reverse("connections:create"), data).status_code == 302
    p = ConnectionProfile.objects.get(owner=user)
    assert (p.host, p.port, p.database, p.username) == ("url-host", 6543, "url_db", "typed_user")
    assert p.password == "url pw"
    assert p.sslmode == "verify-full"


def test_new_form_leaves_port_and_database_empty(signed_in):
    page = signed_in.get(reverse("connections:create")).content.decode()
    assert 'placeholder="5432"' in page and 'value="5432"' not in page


def test_defaults_and_required_fields(signed_in, user):
    response = signed_in.post(
        reverse("connections:create"), form_data(host="", username="", port="", database="")
    )
    assert response.status_code == 200
    assert "Enter a host" in response.content.decode()
    signed_in.post(reverse("connections:create"), form_data(port="", database=""))
    p = ConnectionProfile.objects.get(owner=user)
    assert (p.port, p.database) == (5432, "postgres")


def test_bad_url_is_reported(signed_in):
    response = signed_in.post(reverse("connections:create"), form_data(url="not a url at all"))
    assert response.status_code == 200
    assert "postgresql:// URL" in response.content.decode()


def test_blank_password_keeps_the_saved_one(signed_in, profile):
    data = form_data(name="Saved", password="")
    assert signed_in.post(reverse("connections:edit", args=[profile.pk]), data).status_code == 302
    profile.refresh_from_db()
    assert profile.password == SECRET and profile.port == 5433


def test_clear_and_ask_password_remove_it(signed_in, profile):
    url = reverse("connections:edit", args=[profile.pk])
    signed_in.post(url, form_data(name="Saved", password="", clear_password="on"))
    profile.refresh_from_db()
    assert profile.password == "" and raw_password(profile.pk) == ""

    signed_in.post(url, form_data(name="Saved", password="new-one"))
    profile.refresh_from_db()
    assert profile.password == "new-one"

    signed_in.post(url, form_data(name="Saved", password="ignored", ask_password="on"))
    profile.refresh_from_db()
    assert profile.ask_password and profile.password == ""


def test_names_are_unique_per_owner(signed_in, profile, django_user_model):
    response = signed_in.post(reverse("connections:create"), form_data(name="Saved"))
    assert "already have a connection with this name" in response.content.decode()
    other = django_user_model.objects.create_user(username="other", password="x" * 20)
    ConnectionProfile.objects.create(owner=other, name="Mine", host="h", username="u")
    assert signed_in.post(reverse("connections:create"), form_data(name="Mine")).status_code == 302


def test_other_users_profiles_are_invisible(client, profile, django_user_model):
    django_user_model.objects.create_user(username="mallory", password="mallory-password-1")
    client.login(username="mallory", password="mallory-password-1")
    assert "Saved" not in client.get(reverse("connections:list")).content.decode()
    assert client.get(reverse("connections:edit", args=[profile.pk])).status_code == 404
    assert client.post(reverse("connections:delete", args=[profile.pk])).status_code == 404
    assert client.get(reverse("browser:home", args=[profile.pk])).status_code == 404
    assert client.get(reverse("browser:table", args=[profile.pk])).status_code == 404
    assert ConnectionProfile.objects.filter(pk=profile.pk).exists()


def test_delete_needs_post(signed_in, profile):
    url = reverse("connections:delete", args=[profile.pk])
    assert signed_in.get(url).status_code == 405
    assert signed_in.post(url).status_code == 302
    assert not ConnectionProfile.objects.filter(pk=profile.pk).exists()


def test_list_escapes_names_and_marks_production(signed_in, user):
    ConnectionProfile.objects.create(
        owner=user, name="<b>prod</b>", host="h", username="u", is_production=True, colour="blue"
    )
    page = signed_in.get(reverse("core:home")).content.decode()
    assert "<b>prod</b>" not in page and "&lt;b&gt;prod&lt;/b&gt;" in page
    assert 'data-colour="red"' in page and "Production" in page


def test_conninfo(profile):
    info = profile.conninfo()
    assert "host=db.internal" in info and "sslmode=prefer" in info and "password=" in info
    assert "dbname=other" in profile.conninfo(dbname="other")
    profile.password = ""
    assert "password" not in profile.conninfo()
    assert "password=typed" in profile.conninfo(password="typed")


def test_unlock_rejects_offsite_next(signed_in, profile):
    profile.ask_password = True
    profile.password = ""
    profile.save()
    response = signed_in.get(
        reverse("connections:unlock", args=[profile.pk]), {"next": "https://evil.example/"}
    )
    assert "evil.example" not in response.content.decode()


def test_sign_out_forgets_typed_passwords(signed_in, user, profile):
    vault.put(user.pk, profile.pk, "typed")
    signed_in.post(reverse("accounts:logout"))
    assert vault.get(user.pk, profile.pk) is None


def test_test_endpoint_reports_form_errors(signed_in):
    response = signed_in.post(reverse("connections:test"), form_data(host="", url=""))
    assert "Fix the highlighted fields first" in response.content.decode()


def test_test_endpoint_needs_typed_password_for_ask_profiles(signed_in):
    response = signed_in.post(
        reverse("connections:test"), form_data(ask_password="on", password="")
    )
    assert "Type the password to test" in response.content.decode()
