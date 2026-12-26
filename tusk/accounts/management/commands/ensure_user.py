"""Create Tusk's first user, an administrator, from the environment on first start.

Reads TUSK_USERNAME and TUSK_PASSWORD (or TUSK_PASSWORD_FILE, for Docker
secrets). Does nothing if any user already exists, so it never resets a
password you changed in the app.
"""

import os
from pathlib import Path

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Create the Tusk user from TUSK_USERNAME / TUSK_PASSWORD if no user exists yet."

    def handle(self, *args, **options):
        User = get_user_model()
        if User.objects.exists():
            self.stdout.write("A user already exists; leaving it unchanged.")
            return

        username = os.environ.get("TUSK_USERNAME", "").strip()
        password = os.environ.get("TUSK_PASSWORD", "")
        password_file = os.environ.get("TUSK_PASSWORD_FILE", "")
        if not password and password_file:
            try:
                password = Path(password_file).read_text().rstrip("\r\n")
            except OSError as exc:
                raise CommandError(f"Could not read TUSK_PASSWORD_FILE: {exc.strerror}") from None

        if not username or not password:
            self.stdout.write(
                "No user yet. Set TUSK_USERNAME and TUSK_PASSWORD, or run "
                "`manage.py createsuperuser`."
            )
            return

        user = User(username=username, is_staff=True, is_superuser=True)
        try:
            validate_password(password, user)
        except ValidationError as exc:
            raise CommandError("TUSK_PASSWORD is too weak: " + " ".join(exc.messages)) from None
        user.set_password(password)
        user.save()
        self.stdout.write(f"Created user {username!r}.")
