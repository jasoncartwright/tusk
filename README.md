<p align="center"><img src="docs/tusk-logo.svg" alt="Tusk" width="232" height="64"></p>

Tusk is a self-hosted, single-user web client for PostgreSQL. Save
connections, browse schemas and tables, filter and edit rows, and run SQL
with history, from a browser, on your own server.

> **Status: phase 2 (connect and browse, read-only).** Save connections
> (passwords encrypted at rest, or asked for each time), browse databases,
> schemas and objects, and page through tables of any size with sorting,
> filters, a raw WHERE clause, a row detail view and CSV, TSV, JSON or SQL
> INSERT export. The query editor comes next.

## Run it

Tusk ships as one Docker image and keeps its own data in SQLite on a volume.
It is meant to be reached over a VPN or Tailscale, never the open internet.

```sh
cp .env.example .env
docker compose run --rm tusk keys >> .env   # appends SECRET_KEY and FIELD_ENCRYPTION_KEY
# edit .env: set TUSK_USERNAME, TUSK_PASSWORD and ALLOWED_HOSTS
docker compose up -d --build
```

Tusk listens on `127.0.0.1:8000`. Put HTTPS in front of it, for example with
`tailscale serve --bg 8000`, then add the resulting host name to
`ALLOWED_HOSTS` and its `https://` origin to `CSRF_TRUSTED_ORIGINS`. Cookies
are HTTPS-only by default; for plain HTTP on localhost set `TUSK_HTTPS=0`.

On first start Tusk creates the user named in `TUSK_USERNAME`. After that,
change the password in the app (user menu, top right) or with
`docker compose exec tusk tusk-entrypoint manage changepassword <name>`.

**Back up `FIELD_ENCRYPTION_KEY` separately from the data volume.** Saved
database passwords can't be decrypted without it. To rotate it, put a new key
first in `FIELD_ENCRYPTION_KEY` with the old one after a comma, restart, run
`manage rotate_encryption_key`, then remove the old key.

### Coolify, over Tailscale only

[`compose.coolify.yaml`](compose.coolify.yaml) runs Tusk next to a Tailscale
container that joins your tailnet as its own device and serves Tusk at
`https://tusk.<tailnet>.ts.net`. Nothing is published on the host. In Coolify,
add an application from this repo with the Docker Compose build pack and
`/compose.coolify.yaml` as the compose file, leave every domain empty, and set
the variables listed at the top of that file. Tailscale needs MagicDNS and
HTTPS certificates turned on for the tailnet.

Every option is listed in [`.env.example`](.env.example).

## Security model

Tusk holds database passwords and runs SQL, so it's treated like an admin
console: mandatory login with throttled failures, 30-minute idle and 12-hour
absolute session limits, HTTPS-only `__Host-` cookies, a strict
Content-Security-Policy with no inline script, `X-Frame-Options: DENY`,
`no-store` on every signed-in page, and AES-256-GCM encryption at rest for
secrets with the key kept outside the database. The container runs as a
non-root user with a read-only root filesystem.

## Develop

Requires Python 3.13 and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
uv run python manage.py generate_keys        # copy FIELD_ENCRYPTION_KEY
export DEBUG=1 TUSK_HTTPS=0 FIELD_ENCRYPTION_KEY=...
uv run python manage.py migrate
uv run python manage.py createsuperuser
uv run uvicorn config.asgi:application --reload
```

Tests:

```sh
uv run pytest                 # unit tests; target-server tests are skipped
scripts/test-pg-matrix.sh     # everything, against Postgres 14 to 18 in Docker
```

See [CLAUDE.md](CLAUDE.md) for code conventions, the Baseline target and the
security rules that every change follows.
