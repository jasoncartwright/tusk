import secrets

from django.core.management.base import BaseCommand

from tusk.core import crypto


class Command(BaseCommand):
    help = "Print a new SECRET_KEY and FIELD_ENCRYPTION_KEY for your .env file."
    requires_system_checks = []

    def handle(self, *args, **options):
        self.stdout.write(f"SECRET_KEY={secrets.token_urlsafe(50)}")
        self.stdout.write(f"FIELD_ENCRYPTION_KEY={crypto.generate_key()}")
