from django.apps import AppConfig


class CoreConfig(AppConfig):
    name = "tusk.core"
    label = "core"
    verbose_name = "Tusk core"

    def ready(self):
        from . import checks  # noqa: F401  (registers system checks)
