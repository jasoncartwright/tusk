from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import (
    AuthenticationForm,
    PasswordChangeForm,
    SetPasswordForm,
    UsernameField,
)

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


class TuskSetPasswordForm(SetPasswordForm):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("label_suffix", "")
        super().__init__(*args, **kwargs)


ROLE_HELP = (
    "Members use their own connections and the ones shared with them. "
    "Administrators can also manage users and read the activity log."
)


class UserForm(forms.ModelForm):
    """Someone's role, and whether they can sign in."""

    is_superuser = forms.TypedChoiceField(
        label="Role",
        choices=[("0", "Member"), ("1", "Administrator")],
        coerce=lambda value: value == "1",
        help_text=ROLE_HELP,
    )
    is_active = forms.BooleanField(
        label="Can sign in",
        required=False,
        help_text="Turning this off signs them out and closes what they have open. "
        "Connections they share keep working.",
    )

    class Meta:
        model = get_user_model()
        fields = ["is_superuser", "is_active"]

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("label_suffix", "")
        super().__init__(*args, **kwargs)
        self.initial["is_superuser"] = "1" if self.instance.is_superuser else "0"

    def save(self, commit=True):
        self.instance.is_staff = self.instance.is_superuser
        return super().save(commit)


class NewUserForm(UserForm):
    is_active = None

    class Meta(UserForm.Meta):
        fields = ["username", "is_superuser"]
        field_classes = {"username": UsernameField}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["username"].help_text = "They sign in with this. It can't be changed later."
        self.fields["username"].widget.attrs.update({"autocomplete": "off", "spellcheck": "false"})

    def clean_username(self):
        # "Jason" next to "jason" would be easy to share with by mistake.
        username = self.cleaned_data["username"]
        if get_user_model().objects.filter(username__iexact=username).exists():
            raise forms.ValidationError("There's already a user with this name.")
        return username

    def save(self, commit=True):
        self.instance.set_unusable_password()
        return super().save(commit)
