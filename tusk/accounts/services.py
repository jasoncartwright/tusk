"""Managing users. Administrators only: see user_views.py."""

from __future__ import annotations

from contextlib import contextmanager

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.db import transaction
from django.http import Http404
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from tusk.connections import access
from tusk.connections import services as connections
from tusk.importer.uploads import uploads


@contextmanager
def as_admin(user):
    """A transaction in which ``user`` is certainly still an administrator.

    Nobody can demote, deactivate or delete themselves, so whoever makes a
    change is an administrator who remains. Locking the administrators keeps
    that true when two of them act on each other at once.
    """
    User = get_user_model()
    with transaction.atomic():
        admins = User.objects.select_for_update().filter(is_superuser=True, is_active=True)
        if user.pk not in list(admins.values_list("pk", flat=True)):
            raise Http404
        yield


def sign_in_link(request, user) -> str:
    """A link with which ``user`` chooses a password. It works once, and for
    PASSWORD_RESET_TIMEOUT."""
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    return request.build_absolute_uri(reverse("accounts:link", args=[uid, token]))


def shut_out(user_id: int) -> None:
    """Close everything the user has open: queries, transactions, tunnels."""
    async_to_sync(connections.close_user)(user_id)
    uploads.forget(user_id)


def delete(admin, user) -> list[str]:
    """Delete a user and their own connections. The ones they shared go to
    ``admin``; returns those names."""
    user_id = user.pk
    with as_admin(admin):
        moved = access.hand_over(user, admin)
        gone = list(access.owned(user).values_list("pk", flat=True))
        user.delete()
    shut_out(user_id)
    for profile_id in gone:
        async_to_sync(connections.close)(None, profile_id)
    return [profile.name for profile in moved]
