from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from psycopg.conninfo import make_conninfo

from tusk.core.fields import EncryptedTextField
from tusk.core.pg.certs import root_cert_path


class SSLMode(models.TextChoices):
    DISABLE = "disable", "Disable"
    ALLOW = "allow", "Allow"
    PREFER = "prefer", "Prefer (default)"
    REQUIRE = "require", "Require"
    VERIFY_CA = "verify-ca", "Verify CA"
    VERIFY_FULL = "verify-full", "Verify CA and host name"


VERIFY_MODES = {SSLMode.VERIFY_CA, SSLMode.VERIFY_FULL}


class Colour(models.TextChoices):
    NONE = "", "None"
    RED = "red", "Red"
    ORANGE = "orange", "Orange"
    YELLOW = "yellow", "Yellow"
    GREEN = "green", "Green"
    BLUE = "blue", "Blue"
    PURPLE = "purple", "Purple"
    GREY = "grey", "Grey"


class ConnectionProfile(models.Model):
    """A saved connection to a PostgreSQL server ("favourite").

    The password is encrypted at rest and write-only: it is never rendered
    back into a form or template. Profiles marked ``ask_password`` store no
    password at all; the user types it when connecting and Tusk keeps it in
    process memory only (see tusk.core.pg.pool.PasswordVault).
    """

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="connections"
    )
    name = models.CharField(max_length=100)
    host = models.CharField(
        max_length=255, help_text="Host name, IP address, or a Unix socket directory."
    )
    port = models.PositiveIntegerField(
        default=5432, validators=[MinValueValidator(1), MaxValueValidator(65535)]
    )
    database = models.CharField(max_length=255, default="postgres")
    username = models.CharField(max_length=255)
    password = EncryptedTextField(blank=True, default="")
    ask_password = models.BooleanField(
        "Ask for the password each time",
        default=False,
        help_text="Nothing is saved. Tusk keeps the password in memory until you disconnect, "
        "sign out, or leave it idle for 10 minutes.",
    )
    sslmode = models.CharField(
        "SSL mode", max_length=12, choices=SSLMode.choices, default=SSLMode.PREFER
    )
    ssl_root_cert = models.TextField(
        "Root certificate",
        blank=True,
        default="",
        help_text="PEM text of the CA that signed the server's certificate, for the two Verify "
        "modes. Leave it empty with \u201cVerify CA and host name\u201d to trust public CAs.",
    )
    colour = models.CharField(max_length=10, choices=Colour.choices, blank=True, default="")
    is_production = models.BooleanField(
        "Production server",
        default=False,
        help_text="Shows a red warning strip on every page for this connection.",
    )
    read_only = models.BooleanField(
        "Read-only",
        default=False,
        help_text="Postgres itself refuses writes (default_transaction_read_only).",
    )
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["name", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["owner", "name"], name="unique_connection_name"),
        ]

    def __str__(self):
        return self.name

    @property
    def has_password(self) -> bool:
        return bool(self.password)

    @property
    def strip_colour(self) -> str:
        """The colour of the top strip: production is always red."""
        return "red" if self.is_production else self.colour

    @property
    def version(self) -> str:
        """Changes on every save, so pools for an edited profile start fresh."""
        return self.updated_at.isoformat() if self.updated_at else ""

    @property
    def address(self) -> str:
        return f"{self.username}@{self.host}:{self.port}/{self.database}"

    def conninfo(self, *, password: str | None = None, dbname: str | None = None) -> str:
        """A libpq conninfo string. Holds the password: never log it."""
        params = {
            "host": self.host,
            "port": self.port,
            "dbname": dbname or self.database,
            "user": self.username,
            "sslmode": self.sslmode,
        }
        if self.sslmode in VERIFY_MODES and (path := root_cert_path(self.ssl_root_cert)):
            params["sslrootcert"] = path
        secret = self.password if password is None else password
        if secret:
            params["password"] = secret
        return make_conninfo("", **params)
