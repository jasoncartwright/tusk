from django.apps import AppConfig


class ConnectionsConfig(AppConfig):
    name = "tusk.connections"
    label = "connections"
    verbose_name = "Connections"

    def ready(self):
        from . import signals  # noqa: F401
