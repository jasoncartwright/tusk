"""ASGI entry point. Tusk runs as a single uvicorn worker, because target
database pools and pinned editor sessions live in process memory."""

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

application = get_asgi_application()
