"""SSH tunnels, against an SSH server running inside the test."""

import asyncio
from contextlib import asynccontextmanager

import asyncssh
import pytest
from asgiref.sync import sync_to_async
from django.db import connection as app_db
from django.urls import reverse
from psycopg.conninfo import conninfo_to_dict

from tusk.connections import services
from tusk.connections.models import ConnectionProfile
from tusk.core.pg import tunnel
from tusk.core.pg.pool import pools
from tusk.core.pg.tunnel import HostKeyUntrusted, TunnelError, TunnelSpec

SECRET = "ssh-sëcret"
PASSPHRASE = "open sesame"


def make_key(kind="ssh-ed25519"):
    return asyncssh.generate_private_key(kind)


def private_text(key, passphrase=None):
    return key.export_private_key("openssh", passphrase).decode()


def public_text(key):
    return tunnel.clean_host_key(key.export_public_key("openssh").decode())


CLIENT_KEY = make_key()


class Server(asyncssh.SSHServer):
    passwords_seen: list[str]

    def __init__(self, seen, connections):
        self.seen = seen
        self.connections = connections

    def connection_made(self, conn):
        self.connections.append(conn)

    def password_auth_supported(self):
        return True

    def validate_password(self, username, password):
        self.seen.append(password)
        return username == "tunnel" and password == SECRET

    def public_key_auth_supported(self):
        return True

    def validate_public_key(self, username, key):
        return username == "tunnel" and key == CLIENT_KEY.convert_to_public()

    def connection_requested(self, *args):
        return True


class Running:
    def __init__(self, port, keys, seen, connections):
        self.port = port
        self.host_keys = keys
        self.passwords_seen = seen
        self.connections = connections


@asynccontextmanager
async def ssh_server(*keys):
    keys = keys or (make_key(),)
    seen, connections = [], []
    server = await asyncssh.listen(
        "127.0.0.1",
        0,
        server_host_keys=list(keys),
        server_factory=lambda: Server(seen, connections),
    )
    try:
        yield Running(server.get_port(), keys, seen, connections)
    finally:
        server.close()
        for conn in connections:
            conn.abort()


@asynccontextmanager
async def echo_server():
    async def echo(reader, writer):
        while data := await reader.read(1024):
            writer.write(data)
        writer.close()

    server = await asyncio.start_server(echo, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()


def spec(server, dest_port=1, **overrides):
    values = {
        "host": "127.0.0.1",
        "port": server.port,
        "username": "tunnel",
        "password": SECRET,
        "host_key": public_text(server.host_keys[0]),
        "dest_host": "127.0.0.1",
        "dest_port": dest_port,
    }
    return TunnelSpec(**{**values, **overrides})


async def round_trip(port, data=b"hello"):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(data)
    writer.write_eof()
    try:
        return await reader.read()
    finally:
        writer.close()


# --- The tunnel itself ----------------------------------------------------------------


async def test_unknown_host_key_stops_before_signing_in():
    async with ssh_server() as server:
        with pytest.raises(HostKeyUntrusted) as caught:
            async with tunnel.temporary(spec(server, host_key="")):
                pass
        assert not caught.value.changed
        assert caught.value.host_key == public_text(server.host_keys[0])
        assert caught.value.fingerprint.startswith("SHA256:")
        assert server.passwords_seen == []


async def test_changed_host_key_blocks():
    async with ssh_server() as server:
        with pytest.raises(HostKeyUntrusted) as caught:
            async with tunnel.temporary(spec(server, host_key=public_text(make_key()))):
                pass
        assert caught.value.changed and caught.value.trusted_fingerprint
        assert server.passwords_seen == []


async def test_server_with_several_keys_keeps_showing_the_trusted_one():
    ed, ec = make_key(), make_key("ecdsa-sha2-nistp256")
    async with echo_server() as dest, ssh_server(ed, ec) as server:
        for key in (ed, ec):
            async with tunnel.temporary(spec(server, dest, host_key=public_text(key))) as port:
                assert await round_trip(port) == b"hello"


@pytest.mark.parametrize("by_key", [True, False])
async def test_carries_data_both_ways(by_key):
    big = b"x" * 1_000_000
    auth = {"password": "", "private_key": private_text(CLIENT_KEY)} if by_key else {}
    async with (
        echo_server() as dest,
        ssh_server() as server,
        tunnel.temporary(spec(server, dest, **auth)) as port,
    ):
        assert await asyncio.gather(*(round_trip(port, big) for _ in range(3))) == [big] * 3


async def test_errors_are_readable():
    async with ssh_server() as server:
        for bad, words in (
            ({"password": "wrong"}, "refused to sign in tunnel with this password"),
            ({"password": "", "private_key": private_text(make_key())}, "with this key"),
            ({}, "couldn't connect to 127.0.0.1:1"),
        ):
            with pytest.raises(TunnelError, match=words) as caught:
                async with tunnel.temporary(spec(server, **bad)):
                    pass
            assert SECRET not in str(caught.value)
        gone = spec(server)
    with pytest.raises(TunnelError, match="Couldn't reach the SSH server"):
        async with tunnel.temporary(gone):
            pass


async def test_port_survives_a_dropped_connection_and_idling():
    async with echo_server() as dest, ssh_server() as server:
        manager = tunnel.TunnelManager(idle_seconds=0.1)
        port = await manager.open(1, 1, spec(server, dest))
        server.connections[-1].abort()
        await asyncio.sleep(0.05)
        assert await round_trip(port) == b"hello"
        assert len(server.connections) == 2

        held = manager._items[(1, 1)]
        await asyncio.sleep(0.4)
        assert not held.connected  # idle, so closed
        assert await round_trip(port) == b"hello"
        assert await manager.open(1, 1, spec(server, dest)) == port

        # A busy tunnel stays open however long it takes.
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        await asyncio.sleep(0.4)
        writer.write(b"still here")
        assert await reader.read(100) == b"still here"
        writer.close()

        # Different settings mean a different tunnel.
        assert await manager.open(1, 1, spec(server, dest, dest_host="localhost")) != port
        assert held._closed
        await manager.close_where(1, 1)
        assert not manager._items


def test_spec_hides_secrets():
    text = repr(
        TunnelSpec("h", 22, "u", "d", 5432, password=SECRET, private_key=private_text(CLIENT_KEY))
    )
    assert SECRET not in text and "PRIVATE" not in text


# --- The form -----------------------------------------------------------------------------


def form(**overrides):
    return {
        "name": "Tunnelled",
        "host": "db.internal",
        "username": "app",
        "sslmode": "prefer",
        "use_ssh": "on",
        "ssh_host": "bastion.example",
        "ssh_username": "tunnel",
        "ssh_auth": "key",
        "ssh_private_key": private_text(CLIENT_KEY),
        **overrides,
    }


@pytest.mark.django_db
def test_form_saves_the_key_encrypted_and_never_shows_it(signed_in):
    url = reverse("connections:create")
    locked = private_text(CLIENT_KEY, PASSPHRASE)
    page = signed_in.post(url, form(ssh_private_key=locked)).content.decode()
    assert "This key has a passphrase" in page
    assert locked.splitlines()[1] not in page
    wrong = signed_in.post(url, form(ssh_private_key=locked, ssh_key_passphrase="no"))
    assert "open this key" in wrong.content.decode()
    data = form(ssh_private_key=locked, ssh_key_passphrase=PASSPHRASE)
    assert signed_in.post(url, data).status_code == 302

    profile = ConnectionProfile.objects.get()
    assert asyncssh.import_private_key(profile.ssh_private_key) == CLIENT_KEY
    with app_db.cursor() as cur:
        cur.execute("SELECT ssh_private_key FROM connections_connectionprofile")
        assert cur.fetchone()[0].startswith("tusk1$")

    edit = reverse("connections:edit", args=[profile.pk])
    page = signed_in.get(edit).content.decode()
    assert "A key is saved" in page
    assert profile.ssh_private_key.splitlines()[1] not in page
    # Left empty, the key is kept.
    assert signed_in.post(edit, form(ssh_private_key="")).status_code == 302
    kept = profile.ssh_private_key
    profile.refresh_from_db()
    assert profile.ssh_private_key == kept


@pytest.mark.django_db
def test_form_asks_for_what_ssh_needs(signed_in):
    url = reverse("connections:create")
    page = signed_in.post(
        url, form(ssh_host="", ssh_username="", ssh_private_key="", host="/var/run/postgresql")
    ).content.decode()
    for words in ("SSH server&#x27;s host name", "user name for the SSH", "Paste a private key"):
        assert words in page
    assert "A socket can" in page
    assert (
        "Enter the SSH password" in signed_in.post(url, form(ssh_auth="password")).content.decode()
    )
    assert "a private key Tusk can read" in (
        signed_in.post(url, form(ssh_private_key="nope")).content.decode()
    )


@pytest.mark.django_db
def test_changing_the_ssh_server_forgets_its_key(signed_in, user):
    trusted = public_text(make_key())
    signed_in.post(reverse("connections:create"), form(ssh_host_key=trusted))
    profile = ConnectionProfile.objects.get()
    assert profile.ssh_host_key == trusted
    edit = reverse("connections:edit", args=[profile.pk])
    signed_in.post(edit, form(name="Renamed"))
    profile.refresh_from_db()
    assert profile.ssh_host_key == trusted
    signed_in.post(edit, form(ssh_host="other.example", ssh_host_key=trusted))
    profile.refresh_from_db()
    assert profile.ssh_host_key == ""


@pytest.mark.django_db
def test_host_key_page_is_private_and_checks_the_key(signed_in, user, django_user_model):
    other = django_user_model.objects.create_user("other", password="x")
    theirs = ConnectionProfile.objects.create(owner=other, name="t", host="h", use_ssh=True)
    url = reverse("connections:host_key", args=[theirs.pk])
    assert signed_in.get(url).status_code == 404
    assert signed_in.post(url, {"host_key": "x"}).status_code == 404
    mine = ConnectionProfile.objects.create(owner=user, name="m", host="h", use_ssh=True)
    url = reverse("connections:host_key", args=[mine.pk])
    assert signed_in.post(url, {"host_key": "x"}).status_code == 400
    response = signed_in.post(
        url, {"host_key": public_text(make_key()), "next": "https://evil.example/"}
    )
    assert response["Location"] == reverse("browser:home", args=[mine.pk])


# --- Through to Postgres --------------------------------------------------------------------


@pytest.fixture
def cookie(client, user, password):
    client.login(username=user.username, password=password)
    return client.cookies


@pytest.mark.django_db(transaction=True)
async def test_browse_and_query_through_a_tunnel(async_client, cookie, user, target_pg):
    info = conninfo_to_dict(target_pg[1])
    async_client.cookies = cookie
    async with ssh_server() as server:
        profile = await ConnectionProfile.objects.acreate(
            owner=user,
            name="Tunnelled",
            host=info["host"],
            port=int(info["port"]),
            database=info["dbname"],
            username=info["user"],
            password=info.get("password", ""),
            use_ssh=True,
            ssh_host="127.0.0.1",
            ssh_port=server.port,
            ssh_username="tunnel",
            ssh_auth="password",
            ssh_password=SECRET,
        )
        home = reverse("browser:home", args=[profile.pk])
        asked = await async_client.get(home)
        assert asked.status_code == 302 and "/host-key/" in asked["Location"]
        page = (await async_client.get(asked["Location"])).content.decode()
        key = public_text(server.host_keys[0])
        assert tunnel.fingerprint(key) in page
        assert server.passwords_seen == []

        trusted = await async_client.post(asked["Location"], {"host_key": key, "next": home})
        assert trusted["Location"] == home
        assert (await async_client.get(home)).status_code == 200

        run = reverse("sqlrunner:run", args=[profile.pk])
        result = await async_client.post(run, {"sql": "SELECT 6 * 7 AS answer"})
        assert ">42<" in result.content.decode()

        # Reconnects after the SSH connection drops.
        server.connections[-1].abort()
        await asyncio.sleep(0.05)
        await pools.close_all()
        assert (await async_client.get(home)).status_code == 200

        # A different key from now on is refused, with a warning.
        await sync_to_async(ConnectionProfile.objects.filter(pk=profile.pk).update)(
            ssh_host_key=public_text(make_key())
        )
        await pools.close_all()
        asked = await async_client.get(home)
        page = (await async_client.get(asked["Location"])).content.decode()
        assert "key has changed" in page
        await services.close(user.pk, profile.pk)
        await pools.close_all()


@pytest.mark.django_db(transaction=True)
async def test_connection_test_offers_to_trust_the_key(async_client, cookie, target_pg):
    info = conninfo_to_dict(target_pg[1])
    async_client.cookies = cookie
    async with ssh_server() as server:
        data = form(
            host=info["host"],
            port=info["port"],
            database=info["dbname"],
            username=info["user"],
            password=info.get("password", ""),
            ssh_host="127.0.0.1",
            ssh_port=server.port,
        )
        url = reverse("connections:test")
        page = (await async_client.post(url, data)).content.decode()
        key = public_text(server.host_keys[0])
        assert "Trust this key" in page and key in page
        page = (await async_client.post(url, {**data, "trust_host_key": key})).content.decode()
        assert "Connected." in page
        assert 'name="ssh_host_key"' in page and 'hx-swap-oob="true"' in page
