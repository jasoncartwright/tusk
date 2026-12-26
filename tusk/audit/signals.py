from django.contrib.auth import get_user_model
from django.contrib.auth.signals import user_logged_in, user_logged_out, user_login_failed
from django.dispatch import receiver

from .services import Action, record


@receiver(user_logged_in)
def signed_in(sender, request, user, **kwargs):
    record(request, Action.SIGNED_IN, user=user)


@receiver(user_logged_out)
def signed_out(sender, request, user, **kwargs):
    if user is not None:
        record(request, Action.SIGNED_OUT, user=user)


@receiver(user_login_failed)
def sign_in_failed(sender, credentials, request=None, **kwargs):
    # A name that isn't a user's could be a password typed in the wrong box.
    User = get_user_model()
    name = credentials.get(User.USERNAME_FIELD) or ""
    user = User.objects.filter(username=name).first()
    detail = "" if user else "A name that isn't a user's"
    record(request, Action.SIGN_IN_FAILED, user=user or User(), detail=detail)
