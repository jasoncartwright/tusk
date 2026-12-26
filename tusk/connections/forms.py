from django import forms
from psycopg import ProgrammingError
from psycopg.conninfo import conninfo_to_dict

from tusk.core.pg.certs import has_libpq_default, is_pem

from .models import ConnectionProfile, SSLMode


class ConnectionProfileForm(forms.ModelForm):
    """Create or edit a connection profile.

    The password is write-only: the field is always rendered empty, and
    leaving it empty keeps the saved password. Pasting a ``postgresql://`` URL
    fills in the other fields.
    """

    url = forms.CharField(
        label="Connection URL",
        required=False,
        strip=True,
        help_text="Optional. Paste a postgresql:// URL to fill in the fields below; "
        "anything you type in them wins.",
        widget=forms.TextInput(
            attrs={"autocomplete": "off", "spellcheck": "false", "autocapitalize": "none"}
        ),
    )
    password = forms.CharField(
        required=False,
        strip=False,
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password"}),
    )
    clear_password = forms.BooleanField(label="Remove the saved password", required=False)

    class Meta:
        model = ConnectionProfile
        fields = [
            "name",
            "host",
            "port",
            "database",
            "username",
            "password",
            "ask_password",
            "sslmode",
            "ssl_root_cert",
            "colour",
            "is_production",
            "read_only",
            "notes",
        ]
        widgets = {
            "notes": forms.Textarea(attrs={"rows": 3}),
            "ssl_root_cert": forms.Textarea(
                attrs={
                    "rows": 4,
                    "spellcheck": "false",
                    "autocomplete": "off",
                    "placeholder": "-----BEGIN CERTIFICATE-----",
                }
            ),
            "host": forms.TextInput(attrs={"autocomplete": "off", "spellcheck": "false"}),
            "database": forms.TextInput(attrs={"autocomplete": "off", "spellcheck": "false"}),
            "username": forms.TextInput(attrs={"autocomplete": "off", "spellcheck": "false"}),
        }

    URL_FIELDS = {
        "host": "host",
        "port": "port",
        "dbname": "database",
        "user": "username",
        "password": "password",
        "sslmode": "sslmode",
    }

    def __init__(self, *args, owner=None, **kwargs):
        kwargs.setdefault("label_suffix", "")
        super().__init__(*args, **kwargs)
        self.owner = owner
        # Host, user and so on may come from the URL instead.
        for name in ("host", "database", "username", "port"):
            self.fields[name].required = False
        # Leave port and database empty on a new profile, so a pasted URL can
        # fill them; the defaults apply only when both are empty.
        if not self.instance.pk:
            for name in ("port", "database"):
                self.initial.pop(name, None)
                self.fields[name].initial = None
        self.fields["port"].widget.attrs["placeholder"] = "5432"
        self.fields["database"].widget.attrs["placeholder"] = "postgres"
        if self.instance.pk and self.instance.has_password:
            self.fields["password"].help_text = "A password is saved. Leave this empty to keep it."
        else:
            self.fields["password"].help_text = "Leave empty if the server doesn't need one."
            del self.fields["clear_password"]

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        others = ConnectionProfile.objects.filter(owner=self.owner, name=name)
        if self.instance.pk:
            others = others.exclude(pk=self.instance.pk)
        if others.exists():
            raise forms.ValidationError("You already have a connection with this name.")
        return name

    def clean_ssl_root_cert(self):
        pem = self.cleaned_data["ssl_root_cert"].strip()
        if pem and not is_pem(pem):
            raise forms.ValidationError(
                "This isn't a PEM certificate. Paste the text from -----BEGIN CERTIFICATE----- "
                "to -----END CERTIFICATE-----."
            )
        return pem

    def clean(self):
        cleaned = super().clean()
        url = cleaned.get("url")
        if url:
            try:
                parsed = conninfo_to_dict(url)
            except ProgrammingError:
                self.add_error("url", "This doesn't look like a postgresql:// URL.")
                parsed = {}
            for key, field in self.URL_FIELDS.items():
                value = parsed.get(key)
                if value in (None, "") or cleaned.get(field) not in (None, ""):
                    continue
                if field == "port":
                    try:
                        value = int(str(value).split(",")[0])
                    except ValueError:
                        self.add_error("url", "The URL has an invalid port.")
                        continue
                if field == "sslmode" and value not in SSLMode.values:
                    self.add_error("url", "The URL has an unknown sslmode.")
                    continue
                cleaned[field] = value
            # A typed form field beats the URL, but an untouched sslmode
            # select still says "prefer"; let the URL's choice win there.
            if parsed.get("sslmode") in SSLMode.values and cleaned.get("sslmode") == SSLMode.PREFER:
                cleaned["sslmode"] = parsed["sslmode"]

        if (
            cleaned.get("sslmode") == SSLMode.VERIFY_CA
            and not cleaned.get("ssl_root_cert")
            and "ssl_root_cert" not in self.errors
            and not has_libpq_default()
        ):
            self.add_error("ssl_root_cert", "Verify CA needs the CA's certificate.")

        for field, label in (("host", "a host"), ("username", "a user name")):
            if not cleaned.get(field):
                self.add_error(field, f"Enter {label}, or paste a URL above.")
        if not cleaned.get("database"):
            cleaned["database"] = "postgres"
        if not cleaned.get("port"):
            cleaned["port"] = 5432
        return cleaned

    def _post_clean(self):
        # Write-only password: an empty field keeps whatever is saved.
        saved = self.instance.password if self.instance.pk else ""
        super()._post_clean()
        cleaned = self.cleaned_data
        if cleaned.get("ask_password") or cleaned.get("clear_password"):
            self.instance.password = ""
        elif not cleaned.get("password"):
            self.instance.password = saved

    def save(self, commit=True):
        profile = super().save(commit=False)
        if self.owner is not None:
            profile.owner = self.owner
        if commit:
            profile.save()
        return profile


class PasswordPromptForm(forms.Form):
    password = forms.CharField(
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "current-password", "autofocus": True}),
    )

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("label_suffix", "")
        super().__init__(*args, **kwargs)
