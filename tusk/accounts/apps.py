from django.apps import AppConfig


class AccountsConfig(AppConfig):
    name = "tusk.accounts"
    label = "accounts"
    verbose_name = "Accounts"

    def ready(self):
        # Connects the user_logged_in receiver that stamps sessions for the
        # timeout middleware, even before the first request builds the
        # middleware chain (as in management commands and tests).
        from . import middleware  # noqa: F401
