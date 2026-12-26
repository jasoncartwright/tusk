from django.conf import settings
from django.db import models
from django.utils import timezone


class AuditEvent(models.Model):
    """One line of the activity log: who did what, where and when.

    Names are copied in, so an entry still reads the same after the user or
    the connection is gone. It never holds SQL, row values or secrets.
    """

    class Action(models.TextChoices):
        # The part before the dot is the kind, which the page filters by.
        SIGNED_IN = "auth.in", "Signed in"
        SIGNED_OUT = "auth.out", "Signed out"
        SIGN_IN_FAILED = "auth.failed", "Failed to sign in"
        PASSWORD_CHANGED = "auth.password", "Changed password"

        USER_ADDED = "user.added", "Added user"
        USER_CHANGED = "user.changed", "Changed user"
        USER_LINK = "user.link", "Made a sign-in link"
        USER_DELETED = "user.deleted", "Deleted user"

        CONNECTION_ADDED = "connection.added", "Added connection"
        CONNECTION_CHANGED = "connection.changed", "Changed connection"
        CONNECTION_DELETED = "connection.deleted", "Deleted connection"
        CONNECTION_SHARED = "connection.shared", "Changed sharing"
        HOST_KEY_TRUSTED = "connection.trusted", "Trusted SSH server"

        OPENED = "data.opened", "Opened database"
        RAN_SQL = "data.sql", "Ran SQL"
        EXPORTED = "data.exported", "Downloaded rows"
        EDITED = "data.edited", "Edited rows"
        IMPORTED = "data.imported", "Imported rows"
        STRUCTURE = "data.structure", "Changed structure"

    at = models.DateTimeField(default=timezone.now, db_index=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    actor_name = models.CharField(max_length=150, blank=True, default="")
    action = models.CharField(max_length=30, choices=Action.choices)
    connection = models.CharField(max_length=100, blank=True, default="")
    database = models.CharField(max_length=255, blank=True, default="")
    detail = models.CharField(max_length=500, blank=True, default="")
    address = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        ordering = ["-pk"]

    def __str__(self):
        return f"{self.actor_name}: {self.get_action_display()}"
