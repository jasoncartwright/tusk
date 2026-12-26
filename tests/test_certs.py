"""Root certificates for the verify-ca and verify-full SSL modes."""

import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from django.urls import reverse
from psycopg.conninfo import conninfo_to_dict

from tusk.connections.models import ConnectionProfile
from tusk.core.pg import certs


@pytest.fixture(scope="module")
def pem():
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test CA")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM).decode().strip()


@pytest.fixture(autouse=True)
def no_libpq_default(monkeypatch, tmp_path):
    monkeypatch.delenv("PGSSLROOTCERT", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))


def form(**overrides):
    return {
        "name": "TLS",
        "host": "db.example",
        "username": "u",
        "sslmode": "prefer",
        **overrides,
    }


def test_saved_certificate_reaches_libpq_as_a_private_file(pem):
    profile = ConnectionProfile(host="h", username="u", sslmode="verify-ca", ssl_root_cert=pem)
    path = Path(conninfo_to_dict(profile.conninfo())["sslrootcert"])
    assert path.read_text() == pem
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    path.unlink()  # cleaned up by the system: written again
    assert Path(certs.root_cert_path(pem)).exists()


def test_other_modes_ignore_the_certificate(pem):
    # libpq would turn "require" into "verify-ca" if it were given one.
    profile = ConnectionProfile(host="h", username="u", sslmode="require", ssl_root_cert=pem)
    assert "sslrootcert" not in profile.conninfo()


def test_defaults(monkeypatch, tmp_path):
    bundle = tmp_path / "bundle.crt"
    bundle.touch()
    monkeypatch.setattr(certs, "SYSTEM_BUNDLES", (str(tmp_path / "none"), str(bundle)))
    assert certs.root_cert_path("") == str(bundle)
    monkeypatch.setenv("PGSSLROOTCERT", "/some/root.crt")
    assert certs.root_cert_path("") is None


@pytest.mark.django_db
def test_form_checks_the_certificate(signed_in, pem):
    url = reverse("connections:create")
    page = signed_in.post(url, form(sslmode="verify-ca")).content.decode()
    assert "Verify CA needs" in page
    page = signed_in.post(url, form(sslmode="verify-ca", ssl_root_cert="nope")).content.decode()
    assert "a PEM certificate" in page and "Verify CA needs" not in page
    response = signed_in.post(url, form(sslmode="verify-ca", ssl_root_cert=f"\n{pem}\n"))
    assert response.status_code == 302
    assert ConnectionProfile.objects.get().ssl_root_cert == pem


# --- Client certificates -----------------------------------------------------------


def make_client(name="app"):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(2)
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )

    def key_pem(passphrase=None):
        return key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(passphrase)
            if passphrase
            else serialization.NoEncryption(),
        ).decode()

    return cert.public_bytes(serialization.Encoding.PEM).decode().strip(), key_pem


def test_client_key_reaches_libpq_without_touching_the_disk():
    cert, key_pem = make_client()
    profile = ConnectionProfile(
        host="h", username="u", sslmode="require", ssl_client_cert=cert, ssl_client_key=key_pem()
    )
    info = conninfo_to_dict(profile.conninfo())
    assert Path(info["sslcert"]).read_text() == cert
    path = Path(info["sslkey"])
    assert path.read_text() == key_pem()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    if hasattr(certs.os, "memfd_create"):
        assert str(path).startswith("/proc/self/fd/")
    profile.sslmode = "disable"
    assert "sslkey" not in conninfo_to_dict(profile.conninfo())


@pytest.mark.django_db
def test_form_checks_the_client_certificate(signed_in):
    url = reverse("connections:create")
    cert, key_pem = make_client()
    _, other_pem = make_client()

    def errors(**data):
        return signed_in.post(url, form(ssl_client_cert=cert, **data)).content.decode()

    assert "Paste the certificate&#x27;s private key" in errors()
    assert "belong to the certificate" in errors(ssl_client_key=other_pem())
    assert "a PEM private key" in errors(ssl_client_key="nope")
    assert "has a passphrase" in errors(ssl_client_key=key_pem(b"pw"))
    page = errors(ssl_client_key=key_pem(b"pw"), ssl_client_key_passphrase="wrong")
    assert "open this key" in page and "BEGIN ENCRYPTED" not in page
    data = form(ssl_client_cert=cert, ssl_client_key=key_pem(b"pw"), ssl_client_key_passphrase="pw")
    assert signed_in.post(url, data).status_code == 302
    profile = ConnectionProfile.objects.get()
    assert profile.ssl_client_key == key_pem()

    edit = reverse("connections:edit", args=[profile.pk])
    assert key_pem().splitlines()[1] not in signed_in.get(edit).content.decode()
    signed_in.post(edit, form(ssl_client_cert=cert))
    profile.refresh_from_db()
    assert profile.ssl_client_key == key_pem()  # kept
    signed_in.post(edit, form(ssl_client_cert=""))
    profile.refresh_from_db()
    assert (profile.ssl_client_cert, profile.ssl_client_key) == ("", "")
