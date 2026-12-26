from django.apps import AppConfig


class AuditConfig(AppConfig):
    name = "tusk.audit"
    label = "audit"
    verbose_name = "Activity log"

    def ready(self):
        from . import signals  # noqa: F401
