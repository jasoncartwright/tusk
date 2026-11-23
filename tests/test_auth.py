import time

import pytest
from django.urls import reverse

from tusk.accounts.middleware import LAST_SEEN, LOGIN_AT

pytestmark = pytest.mark.django_db

LOGIN = reverse("accounts:login")
HOME = reverse("core:home")


def test_every_page_needs_login(client):
    response = client.get(HOME)
    assert response.status_code == 302
    assert response["Location"].startswith(LOGIN)


def test_login_page_renders(client):
    response = client.get(LOGIN)
    assert response.status_code == 200
    body = response.content.decode()
    assert 'autocomplete="current-password"' in body
    assert "csrfmiddlewaretoken" in body


def test_sign_in_and_out(client, user, password):
    response = client.post(LOGIN, {"username": user.username, "password": password})
    assert response.status_code == 302 and response["Location"] == HOME
    page = client.get(HOME)
    assert page.status_code == 200
    assert "<h1>Connections</h1>" in page.content.decode()

    response = client.post(reverse("accounts:logout"))
    assert response.status_code == 302
    assert client.get(HOME).status_code == 302


def test_logout_needs_post(signed_in):
    assert signed_in.get(reverse("accounts:logout")).status_code == 405


def test_wrong_password_is_refused(client, user):
    response = client.post(LOGIN, {"username": user.username, "password": "wrong"})
    assert response.status_code == 200
    assert "Please enter a correct username and password" in response.content.decode()


def test_next_cannot_redirect_off_site(client, user, password):
    response = client.post(
        f"{LOGIN}?next=https://evil.example/",
        {"username": user.username, "password": password, "next": "https://evil.example/"},
    )
    assert response["Location"] == HOME


def test_lockout_after_repeated_failures(client, user, password, settings):
    settings.TUSK_LOGIN_MAX_FAILURES = 3
    for _ in range(3):
        client.post(LOGIN, {"username": user.username, "password": "wrong"})
    # Even the right password is refused while locked out.
    response = client.post(LOGIN, {"username": user.username, "password": password})
    assert response.status_code == 200
    assert "Too many failed sign-in attempts" in response.content.decode()


def test_lockout_is_per_address_too(client, user, settings):
    settings.TUSK_LOGIN_MAX_FAILURES = 3
    for name in ("a", "b", "c"):
        client.post(LOGIN, {"username": name, "password": "wrong"})
    response = client.post(LOGIN, {"username": "d", "password": "wrong"})
    assert "Too many failed sign-in attempts" in response.content.decode()


def test_success_clears_username_failures(client, user, password, settings):
    settings.TUSK_LOGIN_MAX_FAILURES = 3
    for _ in range(2):
        client.post(LOGIN, {"username": user.username, "password": "wrong"})
    client.post(LOGIN, {"username": user.username, "password": password})
    client.post(reverse("accounts:logout"))
    client.post(LOGIN, {"username": user.username, "password": "wrong"})
    response = client.post(LOGIN, {"username": user.username, "password": password})
    assert response.status_code == 302


def _age_session(client, *, login_ago, seen_ago):
    session = client.session
    now = int(time.time())
    session[LOGIN_AT] = now - login_ago
    session[LAST_SEEN] = now - seen_ago
    session.save()


def test_idle_timeout(signed_in, settings):
    _age_session(signed_in, login_ago=60, seen_ago=settings.TUSK_SESSION_IDLE_SECONDS + 1)
    response = signed_in.get(HOME)
    assert response.status_code == 302 and response["Location"] == LOGIN
    assert "session expired" in signed_in.get(LOGIN).content.decode()
    assert signed_in.get(HOME).status_code == 302


def test_absolute_timeout(signed_in, settings):
    _age_session(signed_in, login_ago=settings.TUSK_SESSION_MAX_SECONDS + 1, seen_ago=0)
    assert signed_in.get(HOME).status_code == 302


def test_activity_keeps_session_alive(signed_in, settings):
    _age_session(signed_in, login_ago=600, seen_ago=settings.TUSK_SESSION_IDLE_SECONDS - 5)
    assert signed_in.get(HOME).status_code == 200
    assert time.time() - signed_in.session[LAST_SEEN] < 5


def test_expired_htmx_request_gets_client_redirect(signed_in, settings):
    _age_session(signed_in, login_ago=60, seen_ago=settings.TUSK_SESSION_IDLE_SECONDS + 1)
    response = signed_in.get(HOME, headers={"HX-Request": "true"})
    assert response["HX-Redirect"] == LOGIN


def test_password_change(signed_in, user, password):
    new = "another-long-password-456"
    response = signed_in.post(
        reverse("accounts:password_change"),
        {"old_password": password, "new_password1": new, "new_password2": new},
    )
    assert response.status_code == 302
    user.refresh_from_db()
    assert user.check_password(new)
    # Django keeps the current session signed in after a password change.
    assert signed_in.get(HOME).status_code == 200


def test_empty_password_does_not_reset_lockout(client, user, password, settings):
    settings.TUSK_LOGIN_MAX_FAILURES = 3
    for _ in range(2):
        client.post(LOGIN, {"username": user.username, "password": "wrong"})
    client.post(LOGIN, {"username": user.username, "password": ""})
    client.post(LOGIN, {"username": user.username, "password": "wrong"})
    response = client.post(LOGIN, {"username": user.username, "password": password})
    assert "Too many failed sign-in attempts" in response.content.decode()


def test_look_alike_usernames_share_one_counter(client, django_user_model, settings):
    settings.TUSK_LOGIN_MAX_FAILURES = 3
    django_user_model.objects.create_user(username="admin", password="a-long-test-password-123")
    for _ in range(3):
        client.post(LOGIN, {"username": "admin", "password": "wrong"}, REMOTE_ADDR="10.0.0.1")
    # Mathematical bold "a" NFKC-normalises to "a": same account, same lock.
    response = client.post(
        LOGIN,
        {"username": "\U0001d41admin", "password": "a-long-test-password-123"},
        REMOTE_ADDR="10.0.0.2",
    )
    assert "Too many failed sign-in attempts" in response.content.decode()


def test_password_change_signs_out_other_sessions(signed_in, user, password):
    from django.test import Client

    other = Client()
    assert other.login(username=user.username, password=password)
    new = "another-long-password-456"
    signed_in.post(
        reverse("accounts:password_change"),
        {"old_password": password, "new_password1": new, "new_password2": new},
    )
    assert other.get(HOME).status_code == 302
    assert (
        "have been signed out"
        in signed_in.get(reverse("accounts:password_change_done")).content.decode()
    )
