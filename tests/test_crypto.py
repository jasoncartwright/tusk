import base64

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.db import connection

from tests.testapp.models import Secretive
from tusk.core import crypto

KEY_A = crypto.generate_key()
KEY_B = crypto.generate_key()


def test_round_trip():
    token = crypto.encrypt("hunter2 ✓", purpose="p")
    assert token.startswith("tusk1$")
    assert "hunter2" not in token
    assert crypto.decrypt(token, purpose="p") == "hunter2 ✓"


def test_each_encryption_uses_a_fresh_nonce():
    assert crypto.encrypt("same", purpose="p") != crypto.encrypt("same", purpose="p")


def test_purpose_is_bound():
    token = crypto.encrypt("secret", purpose="connections.profile.password")
    with pytest.raises(crypto.DecryptionError):
        crypto.decrypt(token, purpose="connections.profile.ssh_key")


def test_tampering_is_detected():
    token = crypto.encrypt("secret", purpose="p")
    prefix, kid, payload = token.split("$")
    blob = bytearray(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    blob[-1] ^= 0x01
    forged = f"{prefix}${kid}${base64.urlsafe_b64encode(bytes(blob)).rstrip(b'=').decode()}"
    with pytest.raises(crypto.DecryptionError):
        crypto.decrypt(forged, purpose="p")


@pytest.mark.parametrize("token", ["", "plain text", "tusk1$abc", "nope$x$y", "tusk1$xx$!!!"])
def test_garbage_is_rejected(token):
    with pytest.raises(crypto.DecryptionError):
        crypto.decrypt(token, purpose="p")


def test_unknown_key_is_reported(settings):
    settings.FIELD_ENCRYPTION_KEY = KEY_A
    token = crypto.encrypt("secret", purpose="p")
    settings.FIELD_ENCRYPTION_KEY = KEY_B
    with pytest.raises(crypto.DecryptionError, match="not in FIELD_ENCRYPTION_KEY"):
        crypto.decrypt(token, purpose="p")


def test_old_keys_still_decrypt_and_first_key_encrypts(settings):
    settings.FIELD_ENCRYPTION_KEY = KEY_A
    old = crypto.encrypt("secret", purpose="p")
    settings.FIELD_ENCRYPTION_KEY = f"{KEY_B},{KEY_A}"
    assert crypto.decrypt(old, purpose="p") == "secret"
    assert crypto.needs_rotation(old)
    new = crypto.encrypt("secret", purpose="p")
    assert not crypto.needs_rotation(new)


@pytest.mark.parametrize(
    "value, message",
    [
        ("", "not set"),
        ("not base64 at all!", "not valid base64url"),
        (base64.urlsafe_b64encode(b"short").decode(), "must decode to 32 bytes"),
        (f"{KEY_A},{KEY_A}", "duplicate"),
    ],
)
def test_bad_key_configuration(value, message):
    with pytest.raises(ImproperlyConfigured, match=message):
        crypto.parse_keys(value)


def test_error_messages_never_echo_key_material():
    bad = "A" * 40
    with pytest.raises(ImproperlyConfigured) as excinfo:
        crypto.parse_keys(bad)
    assert bad not in str(excinfo.value)


def _stored(pk, column="secret"):
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT {column} FROM testapp_secretive WHERE id = %s", [pk])  # noqa: S608
        return cursor.fetchone()[0]


@pytest.mark.django_db
def test_field_stores_ciphertext_and_reads_plaintext():
    obj = Secretive.objects.create(name="a", secret="pa55word")
    raw = _stored(obj.pk)
    assert raw.startswith("tusk1$") and "pa55word" not in raw
    assert Secretive.objects.get(pk=obj.pk).secret == "pa55word"
    # Bound to model and column: the same token is useless in another column.
    with pytest.raises(crypto.DecryptionError):
        crypto.decrypt(raw, purpose="testapp.secretive.other_secret")


@pytest.mark.django_db
def test_field_keeps_empty_and_null_visible():
    obj = Secretive.objects.create(name="a", secret=None, other_secret="")
    assert _stored(obj.pk) is None
    assert _stored(obj.pk, "other_secret") == ""
    fresh = Secretive.objects.get(pk=obj.pk)
    assert fresh.secret is None and fresh.other_secret == ""


@pytest.mark.django_db
def test_field_is_left_out_of_serialisation():
    from django.core import serializers

    Secretive.objects.create(name="a", secret="pa55word")
    dumped = serializers.serialize("json", Secretive.objects.all())
    assert "pa55word" not in dumped and "tusk1$" not in dumped


@pytest.mark.django_db
def test_rotate_encryption_key(settings, capsys):
    settings.FIELD_ENCRYPTION_KEY = KEY_A
    old = Secretive.objects.create(name="old", secret="one", other_secret="two")
    settings.FIELD_ENCRYPTION_KEY = f"{KEY_B},{KEY_A}"
    current = Secretive.objects.create(name="current", secret="three")
    untouched = _stored(current.pk)

    call_command("rotate_encryption_key")

    assert "Re-encrypted 2 value(s)" in capsys.readouterr().out
    assert _stored(current.pk) == untouched
    settings.FIELD_ENCRYPTION_KEY = KEY_B  # old key gone
    fresh = Secretive.objects.get(pk=old.pk)
    assert (fresh.secret, fresh.other_secret) == ("one", "two")


def test_form_field_never_renders_the_secret():
    field = Secretive._meta.get_field("secret").formfield()
    html = field.widget.render("secret", "pa55word")
    assert "pa55word" not in html and 'type="password"' in html
