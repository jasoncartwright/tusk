"""Shared fixtures.

Target-server tests run once per server listed in TUSK_TEST_PG_URLS, a comma
separated list of ``<major>=<conninfo or URL>`` entries, for example::

    TUSK_TEST_PG_URLS="14=postgresql://postgres:postgres@localhost:5414/postgres,
                       18=postgresql://postgres:postgres@localhost:5418/postgres"

``scripts/test-pg-matrix.sh`` starts Postgres 14 to 18 in Docker and sets it.
Without the variable those tests are skipped, unless TUSK_REQUIRE_PG=1 (as in
CI), which turns the skip into a failure.
"""

import os

import pytest


def _target_servers() -> list[tuple[int, str]]:
    raw = os.environ.get("TUSK_TEST_PG_URLS", "")
    servers = []
    for entry in filter(None, (part.strip() for part in raw.split(","))):
        major, sep, url = entry.partition("=")
        if not sep or not major.strip().isdigit():
            raise pytest.UsageError(
                f"TUSK_TEST_PG_URLS entries look like 16=postgresql://..., got {entry!r}"
            )
        servers.append((int(major), url.strip()))
    return servers


def pytest_generate_tests(metafunc):
    if "target_pg" in metafunc.fixturenames:
        servers = _target_servers()
        if servers:
            metafunc.parametrize(
                "target_pg", servers, ids=[f"pg{major}" for major, _ in servers], indirect=True
            )
        else:
            metafunc.parametrize("target_pg", [None], ids=["no-pg"], indirect=True)


@pytest.fixture
def target_pg(request):
    """(expected major version, conninfo) for one target server."""
    if request.param is None:
        message = "No target servers: set TUSK_TEST_PG_URLS (see tests/conftest.py)."
        if os.environ.get("TUSK_REQUIRE_PG") == "1":
            pytest.fail(message)
        pytest.skip(message)
    return request.param


@pytest.fixture
def password():
    return "a-long-test-password-123"


@pytest.fixture
def user(django_user_model, password):
    return django_user_model.objects.create_user(username="jason", password=password)


@pytest.fixture
def signed_in(client, user, password):
    assert client.login(username=user.username, password=password)
    return client


@pytest.fixture(autouse=True)
def _clear_cache():
    from django.core.cache import cache

    cache.clear()
    yield
    cache.clear()
