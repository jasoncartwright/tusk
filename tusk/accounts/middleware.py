"""Idle and absolute session timeouts.

Django's session cookie age is a single number. Tusk is an admin console, so
it also signs the user out after TUSK_SESSION_IDLE_SECONDS without a request,
and TUSK_SESSION_MAX_SECONDS after sign-in no matter what.
"""

import time

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout
from django.contrib.auth.signals import user_logged_in
from django.dispatch import receiver
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.deprecation import MiddlewareMixin
from django_htmx.http import HttpResponseClientRedirect

LOGIN_AT = "_tusk_login_at"
LAST_SEEN = "_tusk_last_seen"
# Write the last-seen time at most this often, to avoid a session save per request.
TOUCH_INTERVAL = 60


@receiver(user_logged_in)
def _stamp_login(sender, request, user, **kwargs):
    now = int(time.time())
    request.session[LOGIN_AT] = now
    request.session[LAST_SEEN] = now


class SessionTimeoutMiddleware(MiddlewareMixin):
    def process_request(self, request):
        if not request.user.is_authenticated:
            return None
        now = int(time.time())
        login_at = request.session.get(LOGIN_AT)
        last_seen = request.session.get(LAST_SEEN)
        if login_at is None or last_seen is None:
            expired = True
        else:
            expired = (
                now - last_seen > settings.TUSK_SESSION_IDLE_SECONDS
                or now - login_at > settings.TUSK_SESSION_MAX_SECONDS
            )
        if expired:
            logout(request)
            messages.info(request, "Your session expired. Sign in again to continue.")
            login_url = reverse(settings.LOGIN_URL)
            if getattr(request, "htmx", False):
                return HttpResponseClientRedirect(login_url)
            return redirect(login_url)
        if now - last_seen >= TOUCH_INTERVAL:
            request.session[LAST_SEEN] = now
        return None
