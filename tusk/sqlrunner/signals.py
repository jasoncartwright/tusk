from django.contrib.auth.signals import user_logged_out
from django.dispatch import receiver

from tusk.core.pg.editor import sessions


@receiver(user_logged_out)
def close_editor_sessions(sender, request, user, **kwargs):
    """Signing out closes the editor's connections; open transactions roll back."""
    if user is not None:
        sessions.drop_owner_soon(user.pk)
