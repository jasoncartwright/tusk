import pytest
from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command

from tusk.core import crypto


def test_generate_keys(capsys):
    call_command("generate_keys")
    lines = dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines())
    assert len(lines["SECRET_KEY"]) >= 50
    crypto.parse_keys(lines["FIELD_ENCRYPTION_KEY"])


@pytest.mark.django_db
def test_ensure_user_creates_once(monkeypatch, capsys):
    monkeypatch.setenv("TUSK_USERNAME", "jason")
    monkeypatch.setenv("TUSK_PASSWORD", "a-long-test-password-123")
    call_command("ensure_user")
    user = get_user_model().objects.get()
    assert user.username == "jason" and user.check_password("a-long-test-password-123")

    monkeypatch.setenv("TUSK_PASSWORD", "a-different-password-456")
    call_command("ensure_user")
    user.refresh_from_db()
    assert user.check_password("a-long-test-password-123")
    assert "already exists" in capsys.readouterr().out


@pytest.mark.django_db
def test_ensure_user_reads_password_file(monkeypatch, tmp_path):
    secret = tmp_path / "pw"
    secret.write_text("from-a-docker-secret-789\n")
    monkeypatch.setenv("TUSK_USERNAME", "jason")
    monkeypatch.delenv("TUSK_PASSWORD", raising=False)
    monkeypatch.setenv("TUSK_PASSWORD_FILE", str(secret))
    call_command("ensure_user")
    assert get_user_model().objects.get().check_password("from-a-docker-secret-789")


@pytest.mark.django_db
def test_ensure_user_rejects_weak_password(monkeypatch):
    monkeypatch.setenv("TUSK_USERNAME", "jason")
    monkeypatch.setenv("TUSK_PASSWORD", "short")
    with pytest.raises(CommandError, match="too weak"):
        call_command("ensure_user")
    assert not get_user_model().objects.exists()


@pytest.mark.django_db
def test_ensure_user_without_env_is_a_hint(monkeypatch, capsys):
    monkeypatch.delenv("TUSK_USERNAME", raising=False)
    monkeypatch.delenv("TUSK_PASSWORD", raising=False)
    monkeypatch.delenv("TUSK_PASSWORD_FILE", raising=False)
    call_command("ensure_user")
    assert "createsuperuser" in capsys.readouterr().out
