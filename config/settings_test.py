"""Settings for the test suite: fixed keys, fast hashing, in-memory SQLite."""

import os

os.environ.setdefault("SECRET_KEY", "test-secret-key-not-for-production")
os.environ.setdefault(
    # A fixed, public test key. Never use it outside the test suite.
    "FIELD_ENCRYPTION_KEY",
    "dGVzdC1rZXktdGVzdC1rZXktdGVzdC1rZXktdGVzdCE",
)
os.environ.setdefault("TUSK_HTTPS", "0")

from .settings import *  # noqa: F403

DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}
INSTALLED_APPS = [*INSTALLED_APPS, "tests.testapp"]  # noqa: F405
MIDDLEWARE = [m for m in MIDDLEWARE if not m.startswith("whitenoise.")]  # noqa: F405
