from django import forms
from django.contrib.auth import get_user_model
from django.db.models import Q
from psycopg import ProgrammingError
from psycopg.conninfo import conninfo_to_dict

from tusk.core.pg.certs import clean_client_key, has_libpq_default, is_pem, key_matches
from tusk.core.pg.tunnel import clean_host_key, clean_private_key

from .models import ConnectionProfile, ConnectionShare, SSHAuth, SSLMode

NOT_A_CERT = (
    "This isn't a PEM certificate. Paste the text from -----BEGIN CERTIFICATE----- "
    "to -----END CERTIFICATE-----."
)


class WriteOnlyTextarea(forms.Textarea):
    """For a private key: never shows what was typed or saved."""

    def format_value(self, value):
        return ""


def _pem_attrs(kind: str) -> dict:
    return {
        "rows": 4,
        "spellcheck": "false",
        "autocomplete": "off",
        "autocapitalize": "none",
        "placeholder": f"-----BEGIN {kind}-----",
    }


def _key_field() -> forms.CharField:
    return forms.CharField(
        required=False, widget=WriteOnlyTextarea(attrs=_pem_attrs("PRIVATE KEY"))
    )


def _secret_field(label: str, help_text: str = "") -> forms.CharField:
    return forms.CharField(
        label=label,
        required=False,
        strip=False,
        help_text=help_text,
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password"}),
    )


ONE_TIME_HELP = (
    "Only if the key has one. Tusk uses it once, then keeps the key under its own encryption."
)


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
    ssl_client_key = _key_field()
    ssl_client_key_passphrase = _secret_field("Passphrase of that key", ONE_TIME_HELP)
    ssh_password = _secret_field("SSH password")
    ssh_private_key = _key_field()
    ssh_key_passphrase = _secret_field("Passphrase of that key", ONE_TIME_HELP)
    ssh_host_key = forms.CharField(required=False, widget=forms.HiddenInput)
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
            "ssl_client_cert",
            "ssl_client_key",
            "use_ssh",
            "ssh_host",
            "ssh_port",
            "ssh_username",
            "ssh_auth",
            "ssh_password",
            "ssh_private_key",
            "ssh_host_key",
            "colour",
            "is_production",
            "read_only",
            "notes",
        ]
        widgets = {
            "notes": forms.Textarea(attrs={"rows": 3}),
            "ssl_root_cert": forms.Textarea(attrs=_pem_attrs("CERTIFICATE")),
            "ssl_client_cert": forms.Textarea(attrs=_pem_attrs("CERTIFICATE")),
            "ssh_host": forms.TextInput(attrs={"autocomplete": "off", "spellcheck": "false"}),
            "ssh_username": forms.TextInput(attrs={"autocomplete": "off", "spellcheck": "false"}),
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
        for name in ("host", "database", "username", "port", "ssh_port", "ssh_auth"):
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
        for name, label, saved in (
            ("ssl_client_key", "Client certificate's private key", "A key is saved."),
            ("ssh_private_key", "SSH private key", "A key is saved."),
            ("ssh_password", "SSH password", "A password is saved."),
        ):
            self.fields[name].label = label
            if self.instance.pk and getattr(self.instance, name):
                self.fields[name].help_text = f"{saved} Leave this empty to keep it."
        if not self.fields["ssh_private_key"].help_text:
            self.fields[
                "ssh_private_key"
            ].help_text = "The private half, such as the file ~/.ssh/id_ed25519."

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
            raise forms.ValidationError(NOT_A_CERT)
        return pem

    def clean_ssl_client_cert(self):
        pem = self.cleaned_data["ssl_client_cert"].strip()
        if pem and not is_pem(pem):
            raise forms.ValidationError(NOT_A_CERT)
        return pem

    def clean_ssh_host_key(self):
        text = self.cleaned_data["ssh_host_key"]
        try:
            return clean_host_key(text) if text else ""
        except ValueError:
            return ""  # the server's key is asked about again

    def _saved(self, name: str) -> str:
        return getattr(self.instance, name) if self.instance.pk else ""

    def _clean_client_cert(self, cleaned: dict) -> None:
        cert, key = cleaned.get("ssl_client_cert"), cleaned.get("ssl_client_key")
        if "ssl_client_cert" in self.errors:
            return
        if not cert:
            if key:
                self.add_error("ssl_client_cert", "Paste the certificate that goes with the key.")
            return
        if key:
            try:
                key = clean_client_key(key, cleaned.get("ssl_client_key_passphrase", ""))
            except ValueError as exc:
                self.add_error("ssl_client_key", str(exc))
                return
            cleaned["ssl_client_key"] = key
        key = key or self._saved("ssl_client_key")
        if not key:
            self.add_error("ssl_client_key", "Paste the certificate's private key.")
        elif not key_matches(cert, key):
            self.add_error("ssl_client_key", "This key doesn't belong to the certificate.")

    def _clean_ssh(self, cleaned: dict) -> None:
        cleaned["ssh_port"] = cleaned.get("ssh_port") or 22
        cleaned["ssh_auth"] = cleaned.get("ssh_auth") or SSHAuth.KEY
        if cleaned.get("ssh_private_key"):
            try:
                cleaned["ssh_private_key"] = clean_private_key(
                    cleaned["ssh_private_key"], cleaned.get("ssh_key_passphrase", "")
                )
            except ValueError as exc:
                self.add_error("ssh_private_key", str(exc))
        # Trust belongs to one server: forget it when the address changes,
        # unless a test has just confirmed the new server's key.
        address = (cleaned.get("ssh_host"), cleaned["ssh_port"])
        saved = self._saved("ssh_host_key")
        if saved and cleaned.get("ssh_host_key") in ("", saved):
            same = address == (self.instance.ssh_host, self.instance.ssh_port)
            cleaned["ssh_host_key"] = saved if same else ""
        if not cleaned.get("use_ssh"):
            return
        if not cleaned.get("ssh_host"):
            self.add_error("ssh_host", "Enter the SSH server's host name.")
        if not cleaned.get("ssh_username"):
            self.add_error("ssh_username", "Enter a user name for the SSH server.")
        name, message = (
            ("ssh_password", "Enter the SSH password.")
            if cleaned.get("ssh_auth") == SSHAuth.PASSWORD
            else ("ssh_private_key", "Paste a private key.")
        )
        if name not in self.errors and not (cleaned.get(name) or self._saved(name)):
            self.add_error(name, message)
        if str(cleaned.get("host") or "").startswith("/"):
            self.add_error("host", "Enter a host name. A socket can't be reached through SSH.")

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
        self._clean_client_cert(cleaned)
        self._clean_ssh(cleaned)
        return cleaned

    def _post_clean(self):
        # Write-only secrets: an empty field keeps whatever is saved.
        saved = self._saved("password")
        keys = {n: self._saved(n) for n in ("ssl_client_key", "ssh_password", "ssh_private_key")}
        super()._post_clean()
        cleaned = self.cleaned_data
        if cleaned.get("ask_password") or cleaned.get("clear_password"):
            self.instance.password = ""
        elif not cleaned.get("password"):
            self.instance.password = saved
        for name, value in keys.items():
            if not cleaned.get(name):
                setattr(self.instance, name, value)
        if not cleaned.get("ssl_client_cert"):
            self.instance.ssl_client_key = ""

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


class ShareForm(forms.Form):
    """One choice of access for each other user."""

    NONE = ("", "No access")

    def __init__(self, *args, profile: ConnectionProfile, **kwargs):
        kwargs.setdefault("label_suffix", "")
        super().__init__(*args, **kwargs)
        current = dict(profile.shares.values_list("user_id", "access"))
        users = get_user_model().objects.exclude(pk=profile.owner_id)
        # People who can't sign in are only listed if they still have access.
        self.people = list(users.filter(Q(is_active=True) | Q(pk__in=current)).order_by("username"))
        for person in self.people:
            name = person.get_username()
            self.fields[f"user-{person.pk}"] = forms.ChoiceField(
                label=name if person.is_active else f"{name} (can't sign in)",
                choices=[self.NONE, *ConnectionShare.Access.choices],
                required=False,
                initial=current.get(person.pk, ""),
            )

    def wanted(self) -> dict[int, str]:
        choices = {p.pk: self.cleaned_data[f"user-{p.pk}"] for p in self.people}
        return {pk: access for pk, access in choices.items() if access}
