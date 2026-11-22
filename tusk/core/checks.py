"""System checks that stop Tusk from starting with unsafe configuration."""

from django.conf import settings
from django.core.checks import Error, Tags, register
from django.core.exceptions import ImproperlyConfigured

from . import crypto


@register(Tags.security, deploy=False)
def check_encryption_key(app_configs, **kwargs):
    try:
        crypto.parse_keys(getattr(settings, "FIELD_ENCRYPTION_KEY", "") or "")
    except ImproperlyConfigured as exc:
        return [
            Error(
                str(exc),
                hint="Generate one with `python manage.py generate_keys`.",
                id="tusk.E001",
            )
        ]
    return []
