"""The allow-list for where connections may lead."""

import ipaddress
import socket

import pytest
from asgiref.sync import sync_to_async
from django.core.exceptions import ImproperlyConfigured
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from tusk.connections import access, services
from tusk.connections.models import ConnectionProfile
from tusk.core.env import env_int, env_networks
from tusk.core.pg import network, tunnel
from tusk.core.pg.pool import pools

from .test_browser import make_profile
from .test_tunnel import spec, ssh_server


def allow(settings, *ranges):
    settings.TUSK_ALLOWED_NETWORKS = [ipaddress.ip_network(r) for r in ranges]


@pytest.fixture
def dns(monkeypatch):
    names = {}

    async def getaddrinfo(self, host, port, **kwargs):
        if host not in names:
            try:
                return [(0, 0, 0, "", (str(ipaddress.ip_address(host)), 0))]
            except ValueError:
                raise socket.gaierror from None
        return [(0, 0, 0, "", (address, 0)) for address in names[host]]

    monkeypatch.setattr("asyncio.base_events.BaseEventLoop.getaddrinfo", getaddrinfo)
    return names


async def test_no_list_allows_anything():
    assert await network.resolve("whatever.invalid") is None
    assert await network.route("/var/run/postgresql") is None


async def test_checks_the_address_not_the_name(settings, dns):
    allow(settings, "10.0.0.0/8", "fd00::/8")
    dns["db"] = ["10.1.2.3", "169.254.169.254", "fd00::1"]
    dns["evil"] = ["169.254.169.254"]
    assert await network.route("db") == ("db,db", "10.1.2.3,fd00::1")
    assert await network.route("db, 10.9.9.9") == ("db,db,10.9.9.9", "10.1.2.3,fd00::1,10.9.9.9")
    for host in (
        "evil",
        "169.254.169.254",
        "127.0.0.1",
        "::1",
        "::ffff:127.0.0.1",
        "0.0.0.0",  # noqa: S104
        "nowhere",
        "/var/run/postgresql",
        "@socket",
        "",
        "db,evil",
        "db,",
    ):
        with pytest.raises(network.NetworkRefused):
            await network.route(host)
    assert await network.resolve("::ffff:10.0.0.1") == ["::ffff:10.0.0.1"]


def test_conninfo_pins_the_address_and_keeps_the_name():
    profile = ConnectionProfile(host="db", port=5432, database="d", username="u")
    info = conninfo_to_dict(profile.conninfo(route=("db,db", "10.1.2.3,fd00::1")))
    assert info["host"] == "db,db" and info["hostaddr"] == "10.1.2.3,fd00::1"
    # A database name from the URL can't bring settings of its own.
    sly = conninfo_to_dict(profile.conninfo(dbname="x hostaddr=6.6.6.6", route=("db", "10.1.2.3")))
    assert sly["hostaddr"] == "10.1.2.3" and sly["dbname"] == "x hostaddr=6.6.6.6"
    assert make_conninfo("", **sly)


async def test_ssh_servers_are_checked_too(settings):
    async with ssh_server() as server:
        allow(settings, "10.0.0.0/8")
        with pytest.raises(tunnel.TunnelError, match="isn't in a network"):
            async with tunnel.temporary(spec(server)):
                pass
        assert not server.connections
        allow(settings, "127.0.0.0/8")
        with pytest.raises(tunnel.HostKeyUntrusted):
            async with tunnel.temporary(spec(server, host="localhost", host_key="")):
                pass


@pytest.mark.pg
@pytest.mark.django_db(transaction=True)
async def test_every_way_to_connect_is_checked(settings, target_pg, user):
    await sync_to_async(make_profile)(user, target_pg[1])
    profile = await sync_to_async(lambda: access.usable(user)[0])()
    allow(settings, "192.0.2.0/24")
    with pytest.raises(network.NetworkRefused):
        await services.conninfo(profile, "postgres")
    with pytest.raises(network.NetworkRefused):
        async with services.connection(profile):
            pass
    assert "isn't in a network" in (await services.test_connection(profile)).message
    allow(settings, "0.0.0.0/0", "::/0")
    assert (await services.test_connection(profile)).ok
    async with services.connection(profile) as conn:
        assert (await (await conn.execute("SELECT 1")).fetchone()) == (1,)
    await pools.close_all()


def test_settings_are_checked(monkeypatch):
    monkeypatch.setenv("X", "10.0.0.0/8, 192.0.2.7")
    assert [str(n) for n in env_networks("X")] == ["10.0.0.0/8", "192.0.2.7/32"]
    monkeypatch.setenv("X", "db.internal")
    with pytest.raises(ImproperlyConfigured, match="X must be addresses"):
        env_networks("X")
    monkeypatch.setenv("X", "0")
    assert env_int("X", 5, minimum=0) == 0
    with pytest.raises(ImproperlyConfigured):
        env_int("X", 5)
