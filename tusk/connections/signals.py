from django.contrib.auth.signals import user_logged_out
from django.dispatch import receiver

from tusk.core.pg.pool import vault


@receiver(user_logged_out)
def forget_passwords(sender, request, user, **kwargs):
    """Typed passwords live only as long as the sign-in."""
    if user is not None:
        vault.forget(user.pk)
