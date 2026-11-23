from django.conf import settings
from django.db import models
from django.utils import timezone

from tusk.connections.models import ConnectionProfile


class SavedQuery(models.Model):
    """A named query. Saved queries are global; ``profile`` only tags the
    connection the query was written for, so it is listed there first."""

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="saved_queries"
    )
    name = models.CharField(max_length=200)
    sql = models.TextField()
    profile = models.ForeignKey(
        ConnectionProfile,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="saved_queries",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["owner", "name"], name="unique_saved_query_name"),
        ]
        verbose_name_plural = "saved queries"

    def __str__(self):
        return self.name


class QueryHistory(models.Model):
    """One run in the query editor. Passwords in the SQL are redacted
    before it is stored (see tusk.core.pg.sqltext.redact)."""

    class Status(models.TextChoices):
        OK = "ok", "Succeeded"
        ERROR = "error", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="query_history"
    )
    profile = models.ForeignKey(
        ConnectionProfile, on_delete=models.CASCADE, related_name="query_history"
    )
    database = models.CharField(max_length=255)
    sql = models.TextField()
    started_at = models.DateTimeField(default=timezone.now)
    duration_ms = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OK)
    summary = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-started_at", "-pk"]
        indexes = [
            models.Index(fields=["owner", "profile", "-started_at"], name="history_recent"),
            models.Index(fields=["started_at"], name="history_age"),
        ]
        verbose_name_plural = "query history"

    def __str__(self):
        return self.summary or self.sql[:60]

    @property
    def preview(self) -> str:
        text = " ".join(self.sql.split())
        return text if len(text) <= 160 else text[:159] + "…"
