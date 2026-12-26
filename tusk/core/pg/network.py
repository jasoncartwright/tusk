"""The network allow-list: which addresses saved connections may lead to.

With several users, a saved connection is a way to make the server Tusk runs
on open connections inside its own network. ``TUSK_ALLOWED_NETWORKS`` limits
that to the ranges the operator lists. Without it any address is fine.

The rule is about addresses, not names: a name is looked up here, once, and
the caller then connects to the address that was checked (libpq's
``hostaddr``), so a name that changes its answer can't get around the list.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket

from django.conf import settings


class NetworkRefused(Exception):
    """The address isn't allowed, or wasn't found. The message is for the user."""


def is_allowed(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    # ::ffff:10.0.0.1 is 10.0.0.1 by another name.
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return any(ip in network for network in settings.TUSK_ALLOWED_NETWORKS)


async def resolve(host: str) -> list[str] | None:
    """The allowed addresses of ``host``, or None if there's no allow-list."""
    if not settings.TUSK_ALLOWED_NETWORKS:
        return None
    if not host or host.startswith(("/", "@")):
        raise NetworkRefused(
            "This Tusk only connects to allowed networks, so it can't use a Unix socket."
        )
    try:
        found = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise NetworkRefused(f"Couldn't find the address of {host}.") from None
    addresses = list(dict.fromkeys(info[4][0] for info in found))
    if allowed := [a for a in addresses if is_allowed(a)]:
        return allowed
    raise NetworkRefused(
        f"{host} isn't in a network this Tusk may connect to. "
        "Whoever runs it can change that with TUSK_ALLOWED_NETWORKS."
    )


async def route(hosts: str) -> tuple[str, str] | None:
    """libpq's ``host`` and ``hostaddr`` for a profile's host, which may be a
    comma separated list. None if there's no allow-list."""
    if not settings.TUSK_ALLOWED_NETWORKS:
        return None
    names, addresses = [], []
    for host in hosts.split(","):
        for address in await resolve(host.strip()):
            names.append(host.strip())
            addresses.append(address)
    return ",".join(names), ",".join(addresses)
