"""Encryption at rest for secrets (database passwords, SSH keys).

Secrets are sealed with AES-256-GCM using a key from the
``FIELD_ENCRYPTION_KEY`` environment variable. The key never touches the
database. A token looks like::

    tusk1$<key id>$<base64url(nonce || ciphertext || tag)>

* ``key id`` is the first 8 hex characters of SHA-256 over the key, so a
  token says which key sealed it. That makes rotation possible: put the new
  key first in ``FIELD_ENCRYPTION_KEY`` and keep the old one after a comma
  until ``manage.py rotate_encryption_key`` has re-sealed every value.
* The nonce is 96 random bits, fresh for every encryption.
* Each value is bound to a *purpose* (associated data), such as
  ``"connections.connectionprofile.password"``, so a ciphertext copied into a
  different column fails to decrypt.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
from dataclasses import dataclass
from functools import lru_cache

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

TOKEN_PREFIX = "tusk1"  # noqa: S105 (a format tag, not a secret)
KEY_BYTES = 32
NONCE_BYTES = 12


class DecryptionError(Exception):
    """A token could not be decrypted: wrong key, wrong purpose or tampered."""


@dataclass(frozen=True)
class Key:
    id: str
    aead: AESGCM


def generate_key() -> str:
    """Return a new random key, base64url-encoded without padding."""
    return _b64encode(os.urandom(KEY_BYTES))


def key_id(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()[:8]


def parse_keys(value: str) -> list[Key]:
    """Parse a comma-separated FIELD_ENCRYPTION_KEY value.

    Raises ImproperlyConfigured with a message that never echoes key material.
    """
    parts = [part.strip() for part in value.split(",") if part.strip()]
    if not parts:
        raise ImproperlyConfigured(
            "FIELD_ENCRYPTION_KEY is not set. Run `uv run python manage.py generate_keys` "
            "(or `docker compose run --rm tusk keys`) and put the output in your .env file."
        )
    keys: list[Key] = []
    seen: set[str] = set()
    for position, part in enumerate(parts, start=1):
        try:
            raw = _b64decode(part)
        except (binascii.Error, ValueError):
            raise ImproperlyConfigured(
                f"FIELD_ENCRYPTION_KEY entry {position} is not valid base64url."
            ) from None
        if len(raw) != KEY_BYTES:
            raise ImproperlyConfigured(
                f"FIELD_ENCRYPTION_KEY entry {position} must decode to {KEY_BYTES} bytes, "
                f"got {len(raw)}."
            )
        kid = key_id(raw)
        if kid in seen:
            raise ImproperlyConfigured(f"FIELD_ENCRYPTION_KEY entry {position} is a duplicate.")
        seen.add(kid)
        keys.append(Key(id=kid, aead=AESGCM(raw)))
    return keys


@lru_cache(maxsize=4)
def _keys_for(value: str) -> tuple[Key, ...]:
    return tuple(parse_keys(value))


def get_keys() -> tuple[Key, ...]:
    """The configured keys; the first one encrypts."""
    return _keys_for(getattr(settings, "FIELD_ENCRYPTION_KEY", "") or "")


def encrypt(plaintext: str, *, purpose: str) -> str:
    key = get_keys()[0]
    nonce = os.urandom(NONCE_BYTES)
    sealed = key.aead.encrypt(nonce, plaintext.encode("utf-8"), _aad(purpose))
    return f"{TOKEN_PREFIX}${key.id}${_b64encode(nonce + sealed)}"


def decrypt(token: str, *, purpose: str) -> str:
    try:
        prefix, kid, payload = token.split("$")
    except ValueError:
        raise DecryptionError("Not a Tusk encrypted value.") from None
    if prefix != TOKEN_PREFIX:
        raise DecryptionError("Unknown encrypted value format.")
    key = next((k for k in get_keys() if k.id == kid), None)
    if key is None:
        raise DecryptionError(
            f"Value was encrypted with key {kid}, which is not in FIELD_ENCRYPTION_KEY."
        )
    try:
        blob = _b64decode(payload)
    except (binascii.Error, ValueError):
        raise DecryptionError("Encrypted value is corrupt.") from None
    nonce, sealed = blob[:NONCE_BYTES], blob[NONCE_BYTES:]
    try:
        plaintext = key.aead.decrypt(nonce, sealed, _aad(purpose))
    except InvalidTag:
        raise DecryptionError("Encrypted value failed authentication.") from None
    return plaintext.decode("utf-8")


def needs_rotation(token: str) -> bool:
    """True if the token was sealed with a key other than the current one."""
    parts = token.split("$")
    return len(parts) != 3 or parts[1] != get_keys()[0].id


def _aad(purpose: str) -> bytes:
    return f"{TOKEN_PREFIX}:{purpose}".encode()


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    if not text or any(c not in _B64URL_ALPHABET for c in text):
        raise ValueError("invalid base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


_B64URL_ALPHABET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_=")
