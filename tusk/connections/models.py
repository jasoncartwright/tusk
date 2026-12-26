from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from psycopg.conninfo import make_conninfo

from tusk.core.fields import EncryptedTextField
from tusk.core.pg.certs import cert_path, key_path, root_cert_path
from tusk.core.pg.tunnel import TunnelSpec


class SSLMode(models.TextChoices):
    DISABLE = "disable", "Disable"
    ALLOW = "allow", "Allow"
    PREFER = "prefer", "Prefer (default)"
    REQUIRE = "require", "Require"
    VERIFY_CA = "verify-ca", "Verify CA"
    VERIFY_FULL = "verify-full", "Verify CA and host name"


VERIFY_MODES = {SSLMode.VERIFY_CA, SSLMode.VERIFY_FULL}


class SSHAuth(models.TextChoices):
    KEY = "key", "Private key"
    PASSWORD = "password", "Password"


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

    Views get profiles from :mod:`tusk.connections.access`, which decides who
    may use or change one.
    """

    # Whose request this is, set by tusk.connections.access. Not a column.
    used_by_id: int | None = None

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
    ssl_client_cert = models.TextField(
        "Client certificate",
        blank=True,
        default="",
        help_text="PEM text, for servers that ask clients for a certificate. Empty it to "
        "remove the certificate and its key.",
    )
    ssl_client_key = EncryptedTextField("Client certificate's private key", blank=True, default="")
    use_ssh = models.BooleanField(
        "Connect through an SSH server",
        default=False,
        help_text="Tusk signs in to the SSH server and reaches the database from there. "
        "The host above is then looked up by the SSH server.",
    )
    ssh_host = models.CharField("SSH host", max_length=255, blank=True, default="")
    ssh_port = models.PositiveIntegerField(
        "SSH port", default=22, validators=[MinValueValidator(1), MaxValueValidator(65535)]
    )
    ssh_username = models.CharField("SSH user name", max_length=255, blank=True, default="")
    ssh_auth = models.CharField(
        "Sign in to SSH with", max_length=10, choices=SSHAuth.choices, default=SSHAuth.KEY
    )
    ssh_password = EncryptedTextField("SSH password", blank=True, default="")
    ssh_private_key = EncryptedTextField("SSH private key", blank=True, default="")
    # The public key the user confirmed, as "ssh-ed25519 AAAA...". Not a secret.
    ssh_host_key = models.TextField(blank=True, default="")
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

    def save(self, *args, **kwargs):
        # A shared profile can carry a read_only that is only its user's.
        if self.used_by_id is not None and not self.is_mine:
            raise RuntimeError("Only the owner can change a connection.")
        super().save(*args, **kwargs)

    @property
    def has_password(self) -> bool:
        return bool(self.password)

    @property
    def strip_colour(self) -> str:
        """The colour of the top strip: production is always red."""
        return "red" if self.is_production else self.colour

    @property
    def version(self) -> str:
        """Changes on every save, so pools for an edited profile start fresh.
        It also tells a read-only share from a read and write one."""
        stamp = self.updated_at.isoformat() if self.updated_at else ""
        return f"{stamp} read-only" if self.read_only else stamp

    @property
    def user_id(self) -> int:
        """Who is using this profile. Pools, tunnels and typed passwords
        belong to that user, who may not be the owner."""
        if self.used_by_id is None:
            raise RuntimeError("Load the profile with tusk.connections.access first.")
        return self.used_by_id

    @property
    def is_mine(self) -> bool:
        return self.used_by_id == self.owner_id

    @property
    def address(self) -> str:
        return f"{self.username}@{self.host}:{self.port}/{self.database}"

    def tunnel_spec(self) -> TunnelSpec:
        by_key = self.ssh_auth == SSHAuth.KEY
        return TunnelSpec(
            host=self.ssh_host,
            port=self.ssh_port,
            username=self.ssh_username,
            password="" if by_key else self.ssh_password,
            private_key=self.ssh_private_key if by_key else "",
            host_key=self.ssh_host_key,
            dest_host=self.host,
            dest_port=self.port,
        )

    def conninfo(
        self,
        *,
        password: str | None = None,
        dbname: str | None = None,
        tunnel_port: int | None = None,
        route: tuple[str, str] | None = None,
    ) -> str:
        """A libpq conninfo string. Holds the password: never log it.

        ``tunnel_port`` is the local end of the profile's SSH tunnel. The host
        stays the real one, which is what a server certificate is checked for.
        ``route`` is the host and the addresses the network allow-list let
        through (see tusk.core.pg.network).
        """
        params = {
            "host": self.host,
            "port": self.port,
            "dbname": dbname or self.database,
            "user": self.username,
            "sslmode": self.sslmode,
        }
        if self.sslmode in VERIFY_MODES and (path := root_cert_path(self.ssl_root_cert)):
            params["sslrootcert"] = path
        if self.ssl_client_cert and self.sslmode != SSLMode.DISABLE:
            params["sslcert"] = cert_path(self.ssl_client_cert)
            params["sslkey"] = key_path(self.ssl_client_key)
        if route is not None:
            params["host"], params["hostaddr"] = route
        if tunnel_port is not None:
            params |= {"hostaddr": "127.0.0.1", "port": tunnel_port}
        secret = self.password if password is None else password
        if secret:
            params["password"] = secret
        return make_conninfo("", **params)


class ConnectionShare(models.Model):
    """Someone else who may use a connection, but not see its secrets or
    change it."""

    class Access(models.TextChoices):
        READ = "read", "Read-only"
        WRITE = "write", "Read and write"

    profile = models.ForeignKey(ConnectionProfile, on_delete=models.CASCADE, related_name="shares")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="connection_shares"
    )
    access = models.CharField(max_length=5, choices=Access.choices, default=Access.READ)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["profile", "user"], name="one_share_per_user"),
        ]

    def __str__(self):
        return f"{self.profile} with {self.user}"
