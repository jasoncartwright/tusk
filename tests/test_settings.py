import os
import subprocess
import sys
from pathlib import Path

import pytest
from django.core.exceptions import ImproperlyConfigured

from config.settings import _database_from_url

ROOT = Path(__file__).resolve().parent.parent


def test_database_url_keeps_query_options():
    db = _database_from_url("postgresql://tusk:p%40ss@db.example:6543/tusk?sslmode=verify-full")
    assert db["HOST"] == "db.example" and db["PORT"] == "6543" and db["NAME"] == "tusk"
    assert db["PASSWORD"] == "p@ss"
    assert db["OPTIONS"] == {"sslmode": "verify-full"}
    assert db["CONN_MAX_AGE"] == 0


@pytest.mark.parametrize("url", ["mysql://x@y/z", "postgresql://x@y:notaport/z"])
def test_bad_database_urls(url):
    with pytest.raises(ImproperlyConfigured):
        _database_from_url(url)


def test_generate_keys_works_before_any_keys_exist(tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in {"SECRET_KEY", "FIELD_ENCRYPTION_KEY"}}
    env.update(DJANGO_SETTINGS_MODULE="config.settings", TUSK_DATA_DIR=str(tmp_path), DEBUG="0")
    result = subprocess.run(
        [sys.executable, "manage.py", "generate_keys"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.startswith("SECRET_KEY=")
    assert "FIELD_ENCRYPTION_KEY=" in result.stdout
