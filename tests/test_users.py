"""Users, roles, sign-in links and the activity log."""

import re
from datetime import timedelta

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from tusk.audit.models import AuditEvent
from tusk.audit.services import Action, describe_statements, record
from tusk.connections.models import ConnectionProfile, ConnectionShare
from tusk.core.pg.pool import vault
from tusk.sqlrunner.models import SavedQuery

pytestmark = pytest.mark.django_db

NEW = "a-brand-new-password-9"


@pytest.fixture
def admin(user):
    user.is_superuser = True
    user.save()
    return user


@pytest.fixture
def boss(admin, signed_in):
    return signed_in


@pytest.fixture
def ada(django_user_model, password):
    return django_user_model.objects.create_user("ada", password=password)


def sign_in(person, password):
    client = Client()
    assert client.login(username=person.username, password=password)
    return client


def link_in(response) -> str:
    return re.search(r'value="http://testserver([^"]+)"', response.content.decode())[1]


def edit(client, person, **data):
    return client.post(reverse("users:edit", args=[person.pk]), data)


def test_members_cannot_see_admin_pages(ada, admin, password):
    client = sign_in(ada, password)
    for url in (
        reverse("users:list"),
        reverse("users:create"),
        reverse("users:edit", args=[admin.pk]),
        reverse("audit:activity"),
    ):
        assert client.get(url).status_code == 404
    for name in ("users:edit", "users:link", "users:delete"):
        data = {"is_superuser": "1", "is_active": "on"}
        assert client.post(reverse(name, args=[admin.pk]), data).status_code == 404
        assert client.post(reverse(name, args=[ada.pk]), data).status_code == 404
    client.post(reverse("users:create"), {"username": "eve", "is_superuser": "1"})
    ada.refresh_from_db()
    assert not ada.is_superuser and type(ada).objects.count() == 2
    home = client.get("/").content.decode()
    assert reverse("users:list") not in home and reverse("audit:activity") not in home


def test_add_a_user_who_chooses_a_password(boss, django_user_model):
    response = boss.post(reverse("users:create"), {"username": "ada", "is_superuser": "0"})
    ada = django_user_model.objects.get(username="ada")
    assert not ada.is_superuser and not ada.has_usable_password()
    link = link_in(response)

    client = Client()
    page = client.get(link, follow=True)
    assert "Choose a password" in page.content.decode()
    form_url = page.redirect_chain[-1][0]
    weak = client.post(form_url, {"new_password1": "short", "new_password2": "short"})
    assert weak.status_code == 200
    done = client.post(form_url, {"new_password1": NEW, "new_password2": NEW})
    assert done["Location"] == reverse("accounts:login")
    assert client.login(username="ada", password=NEW)
    # Only once.
    again = Client().get(link, follow=True).content.decode()
    assert "no longer works" in again
    actions = set(AuditEvent.objects.values_list("actor_name", "action"))
    assert {("jason", "user.added"), ("jason", "user.link"), ("ada", "auth.password")} <= actions
    assert not AuditEvent.objects.filter(detail__contains=link.split("/")[-2]).exists()


def test_look_alike_names_are_refused(boss):
    page = boss.post(reverse("users:create"), {"username": "Jason", "is_superuser": "0"})
    assert "already a user" in page.content.decode()


def test_nobody_can_change_their_own_role(boss, admin):
    assert edit(boss, admin, is_superuser="0").status_code == 404
    assert boss.post(reverse("users:delete", args=[admin.pk])).status_code == 404
    admin.refresh_from_db()
    assert admin.is_superuser and admin.is_active


def test_roles(boss, ada, password):
    assert edit(boss, ada, is_superuser="1", is_active="on").status_code == 302
    client = sign_in(ada, password)
    assert client.get(reverse("users:list")).status_code == 200
    edit(boss, ada, is_superuser="0", is_active="on")
    assert client.get(reverse("users:list")).status_code == 404
    assert client.get("/").status_code == 200


def test_turning_off_sign_in(boss, ada, password):
    client = sign_in(ada, password)
    vault.put(ada.pk, 1, "typed")
    edit(boss, ada, is_superuser="0")
    assert client.get("/").status_code == 302
    assert not Client().login(username="ada", password=password)
    assert vault.get(ada.pk, 1) is None
    assert boss.post(reverse("users:link", args=[ada.pk])).status_code == 404


def test_deleting_a_user_keeps_what_they_shared(boss, admin, ada, django_user_model):
    bob = django_user_model.objects.create_user("bob")
    make = ConnectionProfile.objects.create
    make(owner=admin, name="Shop", host="h", username="u")
    make(owner=ada, name="Private", host="h", username="u")
    shop = make(owner=ada, name="Shop", host="h", username="u", password="pw")
    for person in (admin, bob):
        ConnectionShare.objects.create(profile=shop, user=person)
    SavedQuery.objects.create(owner=ada, name="q", sql="select 1")
    page = boss.post(reverse("users:delete", args=[ada.pk]), follow=True).content.decode()
    assert "Shop (ada)" in page
    assert not django_user_model.objects.filter(username="ada").exists()
    shop.refresh_from_db()
    assert shop.owner == admin and shop.name == "Shop (ada)" and shop.password == "pw"
    assert list(shop.shares.values_list("user__username", flat=True)) == ["bob"]
    assert not ConnectionProfile.objects.filter(name="Private").exists()
    assert AuditEvent.objects.filter(action=Action.USER_DELETED, detail__contains="ada").exists()


# --- The activity log ---------------------------------------------------------------


def test_failed_sign_ins_never_log_an_unknown_name(client, user):
    login = reverse("accounts:login")
    client.post(login, {"username": user.username, "password": "wrong"})
    client.post(login, {"username": "hunter2-typed-here", "password": "x"})
    unknown, known = AuditEvent.objects.filter(action=Action.SIGN_IN_FAILED)
    assert known.actor_name == user.username and known.address == "127.0.0.1"
    assert unknown.actor_name == "" and "hunter2" not in unknown.detail


def test_activity_page_filters_and_escapes(boss, admin, rf):
    request = rf.get("/")
    request.user = admin
    for number in range(105):
        record(request, Action.EXPORTED, detail=f"<b>{number}</b>")
    page = boss.get(reverse("audit:activity"), {"kind": "data"}).content.decode()
    assert "&lt;b&gt;104&lt;/b&gt;" in page and "<b>104" not in page
    assert "Signed in" not in page.split("<tbody>")[1]
    older = re.search(r'href="(\?[^"]*before=[^"]*)">Older', page)[1].replace("&amp;", "&")
    last = boss.get(reverse("audit:activity") + older).content.decode()
    assert "&lt;b&gt;4&lt;/b&gt;" in last and "&lt;b&gt;5&lt;/b&gt;" not in last
    assert boss.get(reverse("audit:activity"), {"before": "x", "kind": "x"}).status_code == 200


def test_old_entries_go_and_the_log_can_be_turned_off(rf, user, settings):
    request = rf.get("/")
    request.user = user
    record(request, Action.EXPORTED)
    AuditEvent.objects.update(at=timezone.now() - timedelta(days=400))
    record(request, Action.EDITED)
    assert [e.action for e in AuditEvent.objects.all()] == [Action.EDITED]
    settings.TUSK_AUDIT_DAYS = 0
    record(request, Action.EDITED)
    assert AuditEvent.objects.count() == 1


def test_only_known_keywords_are_logged():
    assert describe_statements(["BEGIN", "HUNTER2", ""]) == "3 statements: BEGIN, other, other"
