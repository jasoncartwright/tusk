"""Django settings for Tusk.

Every deploy-time option comes from an environment variable. See
``.env.example`` for the full list with explanations.
"""

from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

from django.core.exceptions import ImproperlyConfigured
from django.utils.csp import CSP

from tusk.core.env import env, env_bool, env_int, env_list, env_networks

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(env("TUSK_DATA_DIR", str(BASE_DIR / "data")))

DEBUG = env_bool("DEBUG", False)

SECRET_KEY = env("SECRET_KEY", "")
if not SECRET_KEY:
    if DEBUG:
        SECRET_KEY = "insecure-dev-only-secret-key"  # noqa: S105
    else:
        raise ImproperlyConfigured(
            "SECRET_KEY is not set. Run `uv run python manage.py generate_keys` "
            "(or `docker compose run --rm tusk keys`) and put the output in your .env file."
        )

# One or more base64url-encoded 32-byte AES keys, comma separated. The first
# encrypts; the rest are only used to decrypt (for key rotation).
FIELD_ENCRYPTION_KEY = env("FIELD_ENCRYPTION_KEY", "")

ALLOWED_HOSTS = env_list("ALLOWED_HOSTS", ["localhost", "127.0.0.1", "[::1]"])
CSRF_TRUSTED_ORIGINS = env_list("CSRF_TRUSTED_ORIGINS", [])

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django_htmx",
    "tusk.core",
    "tusk.audit",
    "tusk.accounts",
    "tusk.connections",
    "tusk.browser",
    "tusk.structure",
    "tusk.sqlrunner",
    "tusk.importer",
    "tusk.tabs",
]

MIDDLEWARE = [
    # Answers /healthz before host validation so container health checks work.
    "tusk.core.middleware.HealthCheckMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django_htmx.middleware.HtmxMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "tusk.accounts.middleware.SessionTimeoutMiddleware",
    "django.contrib.auth.middleware.LoginRequiredMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "django.middleware.csp.ContentSecurityPolicyMiddleware",
    "tusk.core.middleware.SecurityHeadersMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "tusk" / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.template.context_processors.csp",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "tusk.core.context_processors.tusk",
                "tusk.connections.context_processors.connections",
            ],
        },
    },
]

ASGI_APPLICATION = "config.asgi.application"
WSGI_APPLICATION = "config.wsgi.application"


# --- App database ----------------------------------------------------------
# Tusk's own data (users, saved connections, history) lives in SQLite on a
# volume by default. Set TUSK_DATABASE_URL=postgresql://... to use Postgres.
# Target databases are never reached through the ORM; see tusk/core/pg.


def _database_from_url(url: str) -> dict:
    parts = urlsplit(url)
    if parts.scheme not in {"postgres", "postgresql"}:
        raise ImproperlyConfigured("TUSK_DATABASE_URL must be a postgresql:// URL.")
    try:
        port = parts.port
    except ValueError:
        raise ImproperlyConfigured("TUSK_DATABASE_URL has an invalid port.") from None
    return {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": unquote(parts.path.lstrip("/")),
        "USER": unquote(parts.username or ""),
        "PASSWORD": unquote(parts.password or ""),
        "HOST": unquote(parts.hostname or ""),
        "PORT": str(port or ""),
        # Query parameters (sslmode, sslrootcert, ...) go to libpq as-is.
        "OPTIONS": dict(parse_qsl(parts.query)),
        # Persistent connections don't suit ASGI; keep the default of 0.
        "CONN_MAX_AGE": 0,
    }


if database_url := env("TUSK_DATABASE_URL", ""):
    DATABASES = {"default": _database_from_url(database_url)}
else:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": DATA_DIR / "tusk.sqlite3",
            "OPTIONS": {
                "transaction_mode": "IMMEDIATE",
                "timeout": 5,
                "init_command": (
                    "PRAGMA journal_mode=WAL;PRAGMA synchronous=NORMAL;PRAGMA foreign_keys=ON;"
                ),
            },
        }
    }

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"


# --- Authentication and sessions -------------------------------------------

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 12},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LOGIN_URL = "accounts:login"
LOGIN_REDIRECT_URL = "core:home"
LOGOUT_REDIRECT_URL = "accounts:login"

# Idle and absolute session limits, enforced by SessionTimeoutMiddleware.
TUSK_SESSION_IDLE_SECONDS = env_int("TUSK_SESSION_IDLE_MINUTES", 30) * 60
TUSK_SESSION_MAX_SECONDS = env_int("TUSK_SESSION_MAX_HOURS", 12) * 3600
SESSION_COOKIE_AGE = TUSK_SESSION_MAX_SECONDS
SESSION_COOKIE_NAME = "tusk_session"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_NAME = "tusk_csrftoken"
CSRF_COOKIE_HTTPONLY = True
CSRF_COOKIE_SAMESITE = "Strict"

# How long a sign-in link from the Users page works.
PASSWORD_RESET_TIMEOUT = 3 * 24 * 3600

# Failed-login limits, per username and per client address.
TUSK_LOGIN_MAX_FAILURES = env_int("TUSK_LOGIN_MAX_FAILURES", 5)
TUSK_LOGIN_LOCKOUT_SECONDS = env_int("TUSK_LOGIN_LOCKOUT_MINUTES", 15) * 60

# The login rate limiter keeps its counters here. One process serves Tusk
# (connection pools live in memory), so a local-memory cache is enough.
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "tusk",
        # Room for many failure counters, so a flood of junk usernames can't
        # cull a real lockout out of the cache.
        "OPTIONS": {"MAX_ENTRIES": 100_000},
    }
}


# --- HTTPS and security headers --------------------------------------------
# TUSK_HTTPS=1 (the default) marks cookies Secure, so the browser only sends
# them over HTTPS. Put Tusk behind a TLS proxy (Caddy, Traefik, `tailscale
# serve`). Set TUSK_HTTPS=0 only for plain HTTP on localhost.
TUSK_HTTPS = env_bool("TUSK_HTTPS", not DEBUG)
SESSION_COOKIE_SECURE = TUSK_HTTPS
CSRF_COOKIE_SECURE = TUSK_HTTPS
if TUSK_HTTPS:
    SESSION_COOKIE_NAME = "__Host-tusk_session"
    CSRF_COOKIE_NAME = "__Host-tusk_csrftoken"

SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin"
X_FRAME_OPTIONS = "DENY"
# TLS terminates at the proxy in front of Tusk, which also owns HSTS and the
# HTTP-to-HTTPS redirect, so Django's own versions of those checks are noise.
SILENCED_SYSTEM_CHECKS = ["security.W004", "security.W008"]

# Strict CSP: only same-origin scripts and styles, nothing inline, no
# framing. DB values are always rendered autoescaped.
SECURE_CSP = {
    "default-src": [CSP.SELF],
    "script-src": [CSP.SELF, CSP.NONCE],
    "style-src": [CSP.SELF, CSP.NONCE],
    "img-src": [CSP.SELF, "data:"],
    "font-src": [CSP.SELF],
    "connect-src": [CSP.SELF],
    "object-src": [CSP.NONE],
    "base-uri": [CSP.NONE],
    "form-action": [CSP.SELF],
    "frame-ancestors": [CSP.NONE],
}


# --- Static files ----------------------------------------------------------

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "tusk" / "static"]
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": (
            "django.contrib.staticfiles.storage.StaticFilesStorage"
            if DEBUG
            else "whitenoise.storage.CompressedManifestStaticFilesStorage"
        )
    },
}
# The installable-app manifest (static/tusk/manifest.webmanifest).
WHITENOISE_MIMETYPES = {".webmanifest": "application/manifest+json"}


# --- Query limits -----------------------------------------------------------

TUSK_MAX_ROWS = env_int("TUSK_MAX_ROWS", 10_000)
TUSK_STATEMENT_TIMEOUT_MS = env_int("TUSK_STATEMENT_TIMEOUT_SECONDS", 60) * 1000
# The query editor lets a run pick a longer timeout, up to this.
TUSK_MAX_STATEMENT_TIMEOUT_MS = max(
    env_int("TUSK_MAX_STATEMENT_TIMEOUT_SECONDS", 300) * 1000, TUSK_STATEMENT_TIMEOUT_MS
)
# An editor connection idle this long is closed, rolling back any open
# transaction.
TUSK_EDITOR_IDLE_SECONDS = env_int("TUSK_EDITOR_IDLE_MINUTES", 10) * 60
# Query history: kept this many days (0 turns history off), and at most this
# many runs per connection.
TUSK_HISTORY_DAYS = env_int("TUSK_HISTORY_DAYS", 90, minimum=0)
TUSK_HISTORY_MAX_ENTRIES = env_int("TUSK_HISTORY_MAX_ENTRIES", 5000)
# The largest CSV file that can be imported.
TUSK_IMPORT_MAX_MB = env_int("TUSK_IMPORT_MAX_MB", 200)
# Rows per page in the table browser: 50, 100, 200, 500 or 1000.
TUSK_PAGE_SIZE = env_int("TUSK_PAGE_SIZE", 200)
# The table browser counts matching rows after each page loads; a count
# that takes longer than this gives up and shows the planner's estimate.
TUSK_COUNT_TIMEOUT_MS = env_int("TUSK_COUNT_TIMEOUT_SECONDS", 15) * 1000


# --- Network and activity log ------------------------------------------------

# Where saved connections may lead: the database server, or the SSH server in
# front of it. Empty allows any address. See tusk/core/pg/network.py.
TUSK_ALLOWED_NETWORKS = env_networks("TUSK_ALLOWED_NETWORKS")
# The activity log keeps entries this many days (0 turns it off).
TUSK_AUDIT_DAYS = env_int("TUSK_AUDIT_DAYS", 365, minimum=0)


# --- Internationalisation --------------------------------------------------

LANGUAGE_CODE = "en-gb"
TIME_ZONE = env("TZ", "UTC")
USE_I18N = True
USE_TZ = True


# --- Logging ---------------------------------------------------------------
# Logs never include query text, row values or secrets.

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "plain": {"format": "{asctime} {levelname} {name}: {message}", "style": "{"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "plain"},
    },
    "root": {"handlers": ["console"], "level": env("TUSK_LOG_LEVEL", "INFO")},
    "loggers": {
        "django.request": {"level": "WARNING"},
        "django.security": {"level": "WARNING"},
        # Its INFO lines name SSH users and hosts for every connection.
        "asyncssh": {"level": "WARNING"},
    },
}
ADMINS = []
