from django.apps import AppConfig


class SqlRunnerConfig(AppConfig):
    name = "tusk.sqlrunner"
    label = "sqlrunner"
    verbose_name = "Query editor"

    def ready(self):
        from django.conf import settings

        from tusk.core.pg.editor import sessions

        from . import signals  # noqa: F401

        sessions.idle_seconds = settings.TUSK_EDITOR_IDLE_SECONDS
