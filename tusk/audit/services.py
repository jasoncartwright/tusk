"""Writing the activity log.

Say what was done and to which object. Never pass SQL text, row values or
secrets: administrators read this log, and they may not have access to the
connection it's about.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta

from asgiref.sync import sync_to_async
from django.conf import settings
from django.utils import timezone

from tusk.accounts.ratelimit import client_address

from .models import AuditEvent

Action = AuditEvent.Action

# The first word of a statement is the user's text, so only these are copied.
KEYWORDS = frozenset(
    [
        "ABORT",
        "ALTER",
        "ANALYZE",
        "BEGIN",
        "CALL",
        "CHECKPOINT",
        "CLOSE",
        "CLUSTER",
        "COMMENT",
        "COMMIT",
        "COPY",
        "CREATE",
        "DEALLOCATE",
        "DECLARE",
        "DELETE",
        "DISCARD",
        "DO",
        "DROP",
        "END",
        "EXECUTE",
        "EXPLAIN",
        "FETCH",
        "GRANT",
        "IMPORT",
        "INSERT",
        "LISTEN",
        "LOAD",
        "LOCK",
        "MERGE",
        "MOVE",
        "NOTIFY",
        "PREPARE",
        "REASSIGN",
        "REFRESH",
        "REINDEX",
        "RELEASE",
        "RESET",
        "REVOKE",
        "ROLLBACK",
        "SAVEPOINT",
        "SECURITY",
        "SELECT",
        "SET",
        "SHOW",
        "START",
        "TABLE",
        "TRUNCATE",
        "UNLISTEN",
        "UPDATE",
        "VACUUM",
        "VALUES",
        "WITH",
    ]
)


def record(
    request, action: Action, *, user=None, profile=None, database: str = "", detail: str = ""
) -> None:
    """Add an entry. ``user`` is who did it: by default, whoever is signed in."""
    if settings.TUSK_AUDIT_DAYS <= 0:
        return
    if user is None:
        user = request.user
    known = user is not None and user.pk is not None
    AuditEvent.objects.create(
        actor_id=user.pk if known else None,
        actor_name=user.get_username() if known else "",
        action=action,
        connection=profile.name if profile is not None else "",
        database=database[:255],
        detail=detail if len(detail) <= 500 else detail[:499] + "…",
        address=client_address(request)[:64] if request is not None else "",
    )
    cutoff = timezone.now() - timedelta(days=settings.TUSK_AUDIT_DAYS)
    AuditEvent.objects.filter(at__lt=cutoff).delete()


async def arecord(request, action: Action, **kwargs) -> None:
    """``record`` for async views."""
    await sync_to_async(record)(request, action, **kwargs)


def describe_statements(keywords: Iterable[str]) -> str:
    """ "3 statements: BEGIN, UPDATE, COMMIT", for SQL the user wrote."""
    words = [word if word in KEYWORDS else "other" for word in keywords]
    count = "1 statement" if len(words) == 1 else f"{len(words)} statements"
    shown = ", ".join(words[:20]) + (", …" if len(words) > 20 else "")
    return f"{count}: {shown}"
