"""Root certificates for the ``verify-ca`` and ``verify-full`` SSL modes, and
client certificates.

libpq reads certificates from files, so one saved with a profile is written to a
private temporary directory. Those files hold public certificates only. A client
certificate's private key is given to libpq as a file in memory instead, so it
never reaches the disk unencrypted (:func:`key_path`).

With no certificate saved, libpq's own defaults come first
(``PGSSLROOTCERT``, ``~/.postgresql/root.crt``), then the operating system's
bundle of public CAs. libpq's ``sslrootcert=system`` isn't used: the OpenSSL
inside psycopg's binary wheel doesn't look where the system keeps its bundle.
"""

from __future__ import annotations

import functools
import hashlib
import os
import tempfile
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import serialization

SYSTEM_BUNDLES = (
    "/etc/ssl/certs/ca-certificates.crt",  # Debian, Ubuntu, Alpine
    "/etc/pki/tls/certs/ca-bundle.crt",  # Fedora, RHEL
    "/etc/ssl/cert.pem",  # macOS, BSD
)


def is_pem(text: str) -> bool:
    try:
        return bool(x509.load_pem_x509_certificates(text.encode()))
    except ValueError:
        return False


def clean_client_key(text: str, passphrase: str = "") -> str:
    """The private key as PEM without its passphrase, or ValueError with a
    message for the user."""
    secret = passphrase.encode() or None
    try:
        key = serialization.load_pem_private_key(text.strip().encode(), secret)
    except TypeError:
        if passphrase:  # the key has none: ignore it
            return clean_client_key(text)
        raise ValueError("This key has a passphrase. Enter it below.") from None
    except ValueError:
        raise ValueError(
            "That passphrase doesn't open this key, or this isn't a PEM private key."
            if passphrase
            else "This isn't a PEM private key. Paste the whole file, including the "
            "BEGIN and END lines."
        ) from None
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def key_matches(cert_pem: str, key_pem: str) -> bool:
    """Whether the private key belongs to the (first) certificate."""
    cert = x509.load_pem_x509_certificates(cert_pem.encode())[0]
    key = serialization.load_pem_private_key(key_pem.encode(), None)
    return cert.public_key() == key.public_key()


def has_libpq_default() -> bool:
    """Whether libpq finds a root certificate without being told."""
    if os.environ.get("PGSSLROOTCERT"):
        return True
    return (Path("~").expanduser() / ".postgresql" / "root.crt").exists()


@functools.cache
def _directory() -> tempfile.TemporaryDirectory:
    # Readable by this user only, and removed when the process ends.
    return tempfile.TemporaryDirectory(prefix="tusk-certs-")


def cert_path(pem: str) -> str:
    """A file holding this certificate."""
    name = hashlib.sha256(pem.encode()).hexdigest()
    path = Path(_directory().name) / f"{name}.pem"
    if not path.exists():
        # Write aside, then rename: another thread may be connecting.
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as out:
            out.write(pem)
        os.replace(out.name, path)
    return str(path)


@functools.cache
def key_path(pem: str) -> str:
    """The ``sslkey`` for this private key.

    A file in memory where the system has them (Linux), kept for the life of
    the process because pools reconnect whenever they need to. Elsewhere, a
    private temporary file.
    """
    if not hasattr(os, "memfd_create"):
        return cert_path(pem)
    fd = os.memfd_create("tusk-client-key")
    os.fchmod(fd, 0o600)  # libpq refuses a key others could read
    with open(fd, "w", closefd=False) as out:
        out.write(pem)
    return f"/proc/self/fd/{fd}"


def root_cert_path(pem: str) -> str | None:
    """The ``sslrootcert`` to connect with, or None to leave it to libpq."""
    if pem:
        return cert_path(pem)
    if has_libpq_default():
        return None
    return next((p for p in SYSTEM_BUNDLES if os.path.exists(p)), None)
