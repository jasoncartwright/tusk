"""SSH tunnels to target servers.

A :class:`Tunnel` listens on a random port on ``127.0.0.1`` and carries each
connection made to it over one SSH connection to the database server. libpq
then connects with ``hostaddr=127.0.0.1`` and that port, and keeps ``host`` as
the real name, so TLS host name checks still work.

The listening port stays the same for as long as the tunnel exists. The SSH
connection behind it is closed when idle and opened again when needed, so a
pool that remembers the port keeps working.

The server's host key must be one the user has confirmed. It's checked before
Tusk signs in, so an unknown server never sees a password. Nothing here reads
``~/.ssh`` or an SSH agent, and nothing here logs keys or passwords.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import asyncssh

from . import network

logger = logging.getLogger(__name__)

IDLE_SECONDS = 600
CHECK_SECONDS = 60
CONNECT_TIMEOUT = 10
KEEPALIVE_SECONDS = 30
CHUNK = 64 * 1024
# Plain keys only: a host certificate would need its own way to confirm it.
HOST_KEY_ALGORITHMS = (
    "ssh-ed25519",
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "rsa-sha2-256",
    "rsa-sha2-512",
)


class TunnelError(Exception):
    """The tunnel couldn't be opened. The message is for the user."""


class ServerUnreachable(TunnelError):
    """Nothing answered at the SSH server's address."""


class HostKeyUntrusted(TunnelError):
    """The SSH server's key isn't the one the user trusts, or none is yet."""

    def __init__(self, host_key: str, trusted: str):
        self.host_key = host_key
        self.fingerprint = fingerprint(host_key)
        self.changed = bool(trusted)
        self.trusted_fingerprint = fingerprint(trusted) if trusted else ""
        super().__init__(
            "The SSH server's key has changed since you trusted it."
            if self.changed
            else "You haven't trusted this SSH server's key yet."
        )


@dataclass(frozen=True)
class TunnelSpec:
    host: str
    port: int
    username: str
    dest_host: str
    dest_port: int
    password: str = field(default="", repr=False)
    private_key: str = field(default="", repr=False)
    host_key: str = ""


# --- Keys -----------------------------------------------------------------------


def fingerprint(public_key: str) -> str:
    """The SHA-256 fingerprint, as ssh and ssh-keygen print it."""
    return asyncssh.import_public_key(public_key).get_fingerprint()


def clean_host_key(text: str) -> str:
    """The public key in one-line form without its comment, or ValueError."""
    key = asyncssh.import_public_key(text)
    return " ".join(key.export_public_key("openssh").decode().split()[:2])


def clean_private_key(text: str, passphrase: str = "") -> str:
    """The private key without its passphrase, or ValueError with a message
    for the user. It's encrypted with everything else that is saved."""
    try:
        key = asyncssh.import_private_key(text.strip() + "\n", passphrase or None)
    except asyncssh.KeyEncryptionError:
        raise ValueError(
            "That passphrase doesn't open this key."
            if passphrase
            else "This key has a passphrase. Enter it below."
        ) from None
    except asyncssh.KeyImportError as exc:
        if "passphrase" in str(exc).lower():
            raise ValueError("This key has a passphrase. Enter it below.") from None
        raise ValueError(
            "This isn't a private key Tusk can read. Paste the whole file, including "
            "the BEGIN and END lines."
        ) from None
    return key.export_private_key("openssh").decode()


# --- Connecting -------------------------------------------------------------------


class _Client(asyncssh.SSHClient):
    """Accepts only the host key the user has confirmed."""

    def __init__(self, trusted: str):
        self.trusted = trusted
        self.offered = ""

    def validate_host_public_key(self, host, addr, port, key) -> bool:
        self.offered = clean_host_key(key.export_public_key("openssh").decode())
        return bool(self.trusted) and self.offered == self.trusted


def _algorithms(trusted: str) -> list[str]:
    """Ask for the trusted key's type first, so a server with several keys
    keeps showing the one the user confirmed."""
    if not trusted:
        return list(HOST_KEY_ALGORITHMS)
    known = {a.decode() for a in asyncssh.import_public_key(trusted).sig_algorithms}
    return sorted(HOST_KEY_ALGORITHMS, key=lambda name: name not in known)


async def _connect(spec: TunnelSpec) -> asyncssh.SSHClientConnection:
    try:
        addresses = await network.resolve(spec.host)
    except network.NetworkRefused as exc:
        raise TunnelError(str(exc)) from None
    if addresses is None:
        return await _connect_to(spec.host, spec)
    for address in addresses[:-1]:
        try:
            return await _connect_to(address, spec)
        except ServerUnreachable:
            continue
    return await _connect_to(addresses[-1], spec)


async def _connect_to(address: str, spec: TunnelSpec) -> asyncssh.SSHClientConnection:
    """Sign in to the SSH server at ``address``: its host name, or one of the
    addresses the network allow-list let through."""
    client = _Client(spec.host_key)
    keys = [asyncssh.import_private_key(spec.private_key)] if spec.private_key else None
    try:
        return await asyncssh.connect(
            address,
            spec.port,
            username=spec.username,
            password=spec.password or None,
            client_keys=keys,
            client_factory=lambda: client,
            known_hosts=([], [], []),  # so that the client above decides
            server_host_key_algs=_algorithms(spec.host_key),
            config=None,
            agent_path=None,
            connect_timeout=CONNECT_TIMEOUT,
            login_timeout=CONNECT_TIMEOUT,
            keepalive_interval=KEEPALIVE_SECONDS,
        )
    except asyncssh.HostKeyNotVerifiable:
        if client.offered:
            raise HostKeyUntrusted(client.offered, spec.host_key) from None
        raise TunnelError("The SSH server's key couldn't be checked.") from None
    except asyncssh.PermissionDenied:
        what = "key" if spec.private_key else "password"
        raise TunnelError(
            f"The SSH server refused to sign in {spec.username} with this {what}."
        ) from None
    except asyncssh.Error as exc:
        raise TunnelError(f"The SSH connection failed: {exc.reason}") from None
    except TimeoutError:
        raise ServerUnreachable(f"The SSH server {spec.host} didn't answer in time.") from None
    except OSError as exc:
        reason = exc.strerror or str(exc)
        raise ServerUnreachable(f"Couldn't reach the SSH server {spec.host}: {reason}") from None


async def _probe(conn: asyncssh.SSHClientConnection, spec: TunnelSpec) -> None:
    """Check that the SSH server can reach the database server. Through the
    tunnel, libpq could only say that the connection was closed."""
    try:
        _, writer = await asyncio.wait_for(
            conn.open_connection(spec.dest_host, spec.dest_port), CONNECT_TIMEOUT
        )
    except asyncssh.Error as exc:
        raise TunnelError(
            f"The SSH server couldn't connect to {spec.dest_host}:{spec.dest_port}: {exc.reason}"
        ) from None
    except TimeoutError:
        raise TunnelError(
            f"The SSH server couldn't connect to {spec.dest_host}:{spec.dest_port} in time."
        ) from None
    writer.close()


async def _pump(reader, writer) -> None:
    while data := await reader.read(CHUNK):
        writer.write(data)
        await writer.drain()
    writer.write_eof()


class Tunnel:
    def __init__(self, spec: TunnelSpec, *, idle_seconds: float = IDLE_SECONDS):
        self.spec = spec
        self.idle_seconds = idle_seconds
        self.loop = asyncio.get_running_loop()
        self.port = 0
        self.active = 0
        self.last_used = time.monotonic()
        self._lock = asyncio.Lock()
        self._conn: asyncssh.SSHClientConnection | None = None
        self._server: asyncio.Server | None = None
        self._watcher: asyncio.Task | None = None
        self._closed = False

    @property
    def connected(self) -> bool:
        return self._conn is not None and not self._conn.is_closed()

    async def open(self) -> int:
        """Make sure the tunnel works and return its local port."""
        await self._ensure()
        return self.port

    async def _ensure(self) -> asyncssh.SSHClientConnection:
        async with self._lock:
            if self._closed:
                raise TunnelError("The tunnel was closed.")
            self.last_used = time.monotonic()
            if not self.connected:
                conn = await _connect(self.spec)
                try:
                    await _probe(conn, self.spec)
                    if self._server is None:
                        self._server = await asyncio.start_server(self._relay, "127.0.0.1", 0)
                        self.port = self._server.sockets[0].getsockname()[1]
                except BaseException:
                    conn.abort()
                    raise
                self._conn = conn
                if self._watcher is None:
                    self._watcher = asyncio.create_task(self._watch())
            return self._conn

    async def _relay(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Carry one local connection to the database server and back."""
        self.active += 1
        remote = None
        try:
            conn = await self._ensure()
            incoming, remote = await conn.open_connection(self.spec.dest_host, self.spec.dest_port)
            async with asyncio.TaskGroup() as group:
                group.create_task(_pump(reader, remote))
                group.create_task(_pump(incoming, writer))
        except* (asyncssh.Error, TunnelError, OSError):
            pass  # libpq sees the connection close and reports it
        finally:
            self.active -= 1
            self.last_used = time.monotonic()
            for end in (remote, writer):
                if end is not None:
                    with contextlib.suppress(Exception):
                        end.close()

    async def _watch(self) -> None:
        """Close the SSH connection once nothing has used it for a while."""
        while True:
            await asyncio.sleep(min(CHECK_SECONDS, self.idle_seconds))
            async with self._lock:
                idle = time.monotonic() - self.last_used >= self.idle_seconds
                if idle and not self.active and self._conn is not None:
                    self._conn.close()
                    self._conn = None

    async def close(self) -> None:
        self._closed = True
        if self._watcher is not None:
            self._watcher.cancel()
        if self._server is not None:
            self._server.close()
        if self._conn is not None:
            self._conn.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._conn.wait_closed(), 1)
            self._conn = None


class TunnelManager:
    """One tunnel per user and saved profile. Changing how a profile connects replaces
    its tunnel."""

    def __init__(self, *, idle_seconds: float = IDLE_SECONDS):
        self.idle_seconds = idle_seconds
        self._items: dict[tuple[int, int], Tunnel] = {}

    async def open(self, user_id: int, profile_id: int, spec: TunnelSpec) -> int:
        key = (user_id, profile_id)
        tunnel = self._items.get(key)
        loop = asyncio.get_running_loop()
        if tunnel is not None and tunnel.loop is not loop:
            # Only in tests and dev reloads: see PoolManager.get.
            del self._items[key]
            tunnel = None
        if tunnel is None or tunnel.spec != spec:
            old, tunnel = tunnel, Tunnel(spec, idle_seconds=self.idle_seconds)
            self._items[key] = tunnel
            if old is not None:
                await old.close()
        return await tunnel.open()

    async def close_where(self, user_id: int | None, profile_id: int | None = None) -> None:
        """Close one user's tunnels, or everybody's if ``user_id`` is None."""
        for key in list(self._items):
            if user_id not in (None, key[0]) or profile_id not in (None, key[1]):
                continue
            tunnel = self._items.pop(key, None)
            if tunnel is not None and tunnel.loop is asyncio.get_running_loop():
                await tunnel.close()


@asynccontextmanager
async def temporary(spec: TunnelSpec) -> AsyncIterator[int]:
    """A tunnel for one connection test."""
    tunnel = Tunnel(spec)
    try:
        yield await tunnel.open()
    finally:
        await tunnel.close()


tunnels = TunnelManager()
