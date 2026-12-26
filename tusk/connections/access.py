"""Who may use which connection.

Every view gets its :class:`ConnectionProfile` from here, never from the model
directly. A connection belongs to one user, its owner, who can share it:

* **Using** a connection (``usable``, ``aget_usable``) is for its owner and
  the people it's shared with. What they get is marked with who is using it,
  which keys the pools, tunnels and typed passwords, and is read-only if that
  is how it was shared.
* **Changing** it (``owned``, ``get_owned``, ``aget_owned``) is for its owner
  alone, administrators included. Someone who could change the address could
  have the saved password sent to a server of their own.

To anyone else the connection doesn't exist: 404, not 403.
"""

from __future__ import annotations

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.db.models import Count, OuterRef, Q, Subquery
from django.http import Http404
from django.shortcuts import get_object_or_404

from .models import ConnectionProfile, ConnectionShare


def owned(user):
    return ConnectionProfile.objects.filter(owner=user)


def get_owned(user, pk: int) -> ConnectionProfile:
    return _used_by(user, get_object_or_404(owned(user), pk=pk))


aget_owned = sync_to_async(get_owned)


def _usable(user):
    share = ConnectionShare.objects.filter(profile=OuterRef("pk"), user=user)
    return (
        ConnectionProfile.objects.annotate(
            shared_access=Subquery(share.values("access")[:1]),
        )
        .filter(Q(owner=user) | Q(shared_access__isnull=False))
        .select_related("owner")
    )


def _used_by(user, profile: ConnectionProfile) -> ConnectionProfile:
    profile.used_by_id = user.pk
    if profile.owner_id != user.pk and profile.shared_access != ConnectionShare.Access.WRITE:
        profile.read_only = True
    return profile


def usable(user) -> list[ConnectionProfile]:
    """The user's own connections and the ones shared with them."""
    found = _usable(user).annotate(share_count=Count("shares")).order_by("name", "pk")
    return [_used_by(user, profile) for profile in found]


def get_usable(user, pk: int) -> ConnectionProfile:
    profile = _usable(user).filter(pk=pk).first()
    if profile is None:
        raise Http404("No such connection.")
    return _used_by(user, profile)


aget_usable = sync_to_async(get_usable)


def has_colleagues(user) -> bool:
    """Whether there's anyone to share with. Someone using Tusk alone never
    sees sharing."""
    return get_user_model().objects.filter(is_active=True).exclude(pk=user.pk).exists()


def set_shares(profile: ConnectionProfile, wanted: dict[int, str]) -> dict[int, str]:
    """Share with exactly these users (user id to access). Returns what
    changed, with "" for the ones it's no longer shared with."""
    current = dict(profile.shares.values_list("user_id", "access"))
    changed = {uid: access for uid, access in wanted.items() if current.get(uid) != access}
    for uid, access in changed.items():
        ConnectionShare.objects.update_or_create(
            profile=profile, user_id=uid, defaults={"access": access}
        )
    gone = current.keys() - wanted.keys()
    profile.shares.filter(user_id__in=gone).delete()
    # Their saved queries lose the tag, as when a connection is deleted.
    profile.saved_queries.filter(owner_id__in=gone).update(profile=None)
    return changed | dict.fromkeys(gone, "")


def hand_over(user, heir) -> list[ConnectionProfile]:
    """Give the connections ``user`` shares to ``heir``, so that the people
    using them keep them when ``user`` is deleted."""
    moved = list(owned(user).filter(shares__isnull=False).distinct())
    for profile in moved:
        name, number = profile.name, 1
        while owned(heir).filter(name=name).exists():
            suffix = f" ({user.get_username()[:40]}{f' {number}' if number > 1 else ''})"
            name = profile.name[: 100 - len(suffix)] + suffix
            number += 1
        # update() leaves updated_at alone, so nobody's open work is closed.
        ConnectionProfile.objects.filter(pk=profile.pk).update(owner=heir, name=name)
        profile.shares.filter(user=heir).delete()
    return moved
