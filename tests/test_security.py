import pytest
from django.core.management import call_command
from django.urls import reverse

pytestmark = pytest.mark.django_db


def test_security_headers_on_login(client):
    response = client.get(reverse("accounts:login"))
    csp = response["Content-Security-Policy"]
    assert "default-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "unsafe-inline" not in csp and "unsafe-eval" not in csp
    assert response["X-Frame-Options"] == "DENY"
    assert response["X-Content-Type-Options"] == "nosniff"
    assert response["Referrer-Policy"] == "same-origin"
    assert response["Cross-Origin-Opener-Policy"] == "same-origin"
    assert "camera=()" in response["Permissions-Policy"]


def test_csp_nonce_is_applied_to_assets(client):
    response = client.get(reverse("accounts:login"))
    nonce = response["Content-Security-Policy"].split("'nonce-")[1].split("'")[0]
    assert f'nonce="{nonce}"' in response.content.decode()


def test_signed_in_pages_are_not_cached(signed_in):
    response = signed_in.get(reverse("core:home"))
    assert "no-store" in response["Cache-Control"]


def test_healthz_skips_host_check_and_login(client, settings):
    settings.ALLOWED_HOSTS = ["tusk.example"]
    response = client.get("/healthz", headers={"host": "127.0.0.1:8000"})
    assert response.status_code == 200 and response.content == b"ok\n"


def test_other_hosts_still_rejected(client, settings):
    settings.ALLOWED_HOSTS = ["tusk.example"]
    response = client.get(reverse("accounts:login"), headers={"host": "evil.example"})
    assert response.status_code == 400


def test_usernames_are_escaped(client, django_user_model):
    django_user_model.objects.create_user(username="<b>x</b>", password="pw-long-enough-1")
    client.login(username="<b>x</b>", password="pw-long-enough-1")
    body = client.get(reverse("core:home")).content.decode()
    assert "<b>x</b>" not in body and "&lt;b&gt;x&lt;/b&gt;" in body


def test_system_checks_pass():
    call_command("check", fail_level="WARNING")


def test_missing_encryption_key_fails_checks(settings):
    from django.core.management.base import SystemCheckError

    settings.FIELD_ENCRYPTION_KEY = ""
    with pytest.raises(SystemCheckError, match=r"tusk\.E001"):
        call_command("check")


def test_no_missing_migrations():
    call_command("makemigrations", "--check", "--dry-run", verbosity=0)
