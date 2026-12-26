"""Root certificates for the ``verify-ca`` and ``verify-full`` SSL modes.

libpq reads the root certificate from a file, so a certificate saved with a
profile is written to a private temporary directory. The files hold public
certificates only, never keys.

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


def has_libpq_default() -> bool:
    """Whether libpq finds a root certificate without being told."""
    if os.environ.get("PGSSLROOTCERT"):
        return True
    return (Path("~").expanduser() / ".postgresql" / "root.crt").exists()


@functools.cache
def _directory() -> tempfile.TemporaryDirectory:
    # Readable by this user only, and removed when the process ends.
    return tempfile.TemporaryDirectory(prefix="tusk-certs-")


def root_cert_path(pem: str) -> str | None:
    """The ``sslrootcert`` to connect with, or None to leave it to libpq."""
    if pem:
        name = hashlib.sha256(pem.encode()).hexdigest()
        path = Path(_directory().name) / f"{name}.pem"
        if not path.exists():
            # Write aside, then rename: another thread may be connecting.
            with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as out:
                out.write(pem)
            os.replace(out.name, path)
        return str(path)
    if has_libpq_default():
        return None
    return next((p for p in SYSTEM_BUNDLES if os.path.exists(p)), None)
