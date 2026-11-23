from django import forms
from django.contrib.auth.forms import AuthenticationForm, PasswordChangeForm

from . import ratelimit


class TuskAuthenticationForm(AuthenticationForm):
    """Django's login form with failed-attempt throttling."""

    error_messages = {
        **AuthenticationForm.error_messages,
        "locked_out": ("Too many failed sign-in attempts. Wait a few minutes and try again."),
    }

    def __init__(self, request=None, *args, **kwargs):
        kwargs.setdefault("label_suffix", "")
        super().__init__(request, *args, **kwargs)
        self.fields["username"].widget.attrs.update(
            {"autocomplete": "username", "autocapitalize": "none", "spellcheck": "false"}
        )
        self.fields["password"].widget.attrs.update({"autocomplete": "current-password"})

    def clean(self):
        username = self.data.get("username", "") or ""
        address = ratelimit.client_address(self.request) if self.request else "unknown"
        if ratelimit.is_locked_out(username, address):
            raise forms.ValidationError(self.error_messages["locked_out"], code="locked_out")
        try:
            cleaned = super().clean()
        except forms.ValidationError:
            ratelimit.record_failure(username, address)
            raise
        # super().clean() returns quietly when a field (say, the password) is
        # missing, so only clear the counters after a real authentication.
        if self.get_user() is not None:
            ratelimit.clear(username, address)
        return cleaned


class TuskPasswordChangeForm(PasswordChangeForm):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("label_suffix", "")
        super().__init__(*args, **kwargs)
