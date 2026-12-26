from django.conf import settings
from django.db import models
from django.utils import timezone

from tusk.connections.models import ConnectionProfile
from tusk.sqlrunner.models import SavedQuery


class OpenTab(models.Model):
    """A table or query the user has open on one connection and database.

    Tabs outlive the sign-in, so the same ones are there next time. What's
    typed in a query tab is a draft in the browser (see editor.js), not here:
    ``sql`` is only the text the tab was opened with.
    """

    class Kind(models.TextChoices):
        TABLE = "table", "Table"
        QUERY = "query", "Query"

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="open_tabs"
    )
    profile = models.ForeignKey(
        ConnectionProfile, on_delete=models.CASCADE, related_name="open_tabs"
    )
    database = models.CharField(max_length=255)
    kind = models.CharField(max_length=5, choices=Kind.choices)
    # A table tab's table.
    schema = models.CharField(max_length=255, blank=True, default="")
    table = models.CharField(max_length=255, blank=True, default="")
    # A query tab's saved query, or its number ("Query 2") and starting text.
    saved = models.ForeignKey(
        SavedQuery, on_delete=models.SET_NULL, null=True, blank=True, related_name="open_tabs"
    )
    number = models.PositiveIntegerField(default=0)
    sql = models.TextField(blank=True, default="")
    used_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["owner", "profile", "database", "schema", "table"],
                condition=models.Q(kind="table"),
                name="one_tab_per_table",
            ),
        ]

    def __str__(self):
        return self.title

    @property
    def title(self) -> str:
        if self.kind == self.Kind.TABLE:
            return self.table
        return self.saved.name if self.saved else f"Query {self.number}"

    @property
    def text(self) -> str:
        """What a query tab holds before anything is typed in it."""
        return self.saved.sql if self.saved else self.sql
