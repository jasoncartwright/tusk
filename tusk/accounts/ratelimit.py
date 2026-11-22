"""Failed-login throttling.

Counts failures per username and per client address in the cache. Once either
count reaches TUSK_LOGIN_MAX_FAILURES, further attempts for it are refused
until TUSK_LOGIN_LOCKOUT_SECONDS have passed since the last failure, even with
the right password. A successful sign-in clears both counters.
"""

import hashlib
import unicodedata

from django.conf import settings
from django.core.cache import cache

_PREFIX = "tusk:login-failures"


def client_address(request) -> str:
    # uvicorn rewrites REMOTE_ADDR from X-Forwarded-For only when the direct
    # peer is listed in FORWARDED_ALLOW_IPS. compose.yaml sets that to the
    # Docker network gateway, which is where a proxy on the host (Caddy,
    # `tailscale serve`) connects from; the port is bound to 127.0.0.1, so
    # only host processes can reach it and claim a forwarded address.
    return request.META.get("REMOTE_ADDR") or "unknown"


def normalise_username(username: str) -> str:
    """Match the spelling Django authenticates (UsernameField applies NFKC),
    so look-alike spellings of one name share one counter."""
    return unicodedata.normalize("NFKC", username).strip().casefold()


def _keys(username: str, address: str) -> list[str]:
    name = hashlib.sha256(normalise_username(username).encode()).hexdigest()
    return [f"{_PREFIX}:user:{name}", f"{_PREFIX}:addr:{address}"]


def is_locked_out(username: str, address: str) -> bool:
    limit = settings.TUSK_LOGIN_MAX_FAILURES
    counts = cache.get_many(_keys(username, address))
    return any(count >= limit for count in counts.values())


def record_failure(username: str, address: str) -> None:
    timeout = settings.TUSK_LOGIN_LOCKOUT_SECONDS
    for key in _keys(username, address):
        if cache.add(key, 1, timeout):
            continue
        try:
            cache.incr(key)
        except ValueError:  # expired between add() and incr()
            cache.set(key, 1, timeout)
        else:
            cache.touch(key, timeout)


def clear(username: str, address: str) -> None:
    """Forget failures after a successful sign-in (which needs the password)."""
    cache.delete_many(_keys(username, address))
