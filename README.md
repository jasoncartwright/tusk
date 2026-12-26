<p align="center"><img src="docs/tusk-logo.svg" alt="Tusk" width="232" height="64"></p>

Tusk is a PostgreSQL client that runs in your browser, on your own server.
Save connections, browse tables, edit rows and run SQL. Use it alone or with a
small team. It works with Postgres 14 to 18.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/browse-dark.png">
  <img src="docs/screenshots/browse-light.png" alt="The orders table in Tusk, filtered to shipped orders and sorted by total, with other tables and queries open in tabs">
</picture>

## What it does

- **Browse** databases, schemas, tables, views, functions and more. Sort,
  filter or type a `WHERE` clause, and export as CSV, TSV, JSON or SQL
  `INSERT`s. Follow a foreign key to the row it refers to, and back.
- **Import CSV files** into a table, or into a new one with the column types
  worked out for you.
- **Edit rows** in the grid like a spreadsheet, including copy and paste.
  Changes wait until you review the exact SQL, then save in one transaction.
- **Change tables**: columns, indexes, constraints, keys and comments. Create
  and drop tables too. You see the `ALTER` statements first, and they apply
  together or not at all.
- **Run SQL** with highlighting, autocomplete, several result sets, cancel,
  `EXPLAIN`, a formatter, transactions that stay open between runs, history and
  saved queries.
- **Keep several things open.** Tables and queries open in tabs that are still
  there next time. Each query tab has its own draft and its own transaction.
- **Reach private servers** through an SSH tunnel, and sign in with a client
  certificate if the server wants one.
- **Avoid accidents.** Mark a connection read-only, or mark it as production
  to type the database name before any write. `DROP`, `TRUNCATE`, and `DELETE`
  or `UPDATE` without `WHERE` always ask first.

- **Share with a team.** Add users, and share a connection read-only or read and
  write without giving away its password. An activity log shows who did what.

Press <kbd>?</kbd> in the app for keyboard shortcuts, or
<kbd>Ctrl</kbd>/<kbd>⌘</kbd> <kbd>K</kbd> to jump to a table, query or
connection.

## A quick tour

### Edit rows like a spreadsheet, and see the SQL before it runs

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/edit-dark.png">
  <img src="docs/screenshots/edit-light.png" alt="The Review changes dialog, showing the three UPDATE statements that will run">
</picture>

### Change a table, and see the SQL before it runs

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/structure-dark.png">
  <img src="docs/screenshots/structure-light.png" alt="The Structure tab with a renamed column and a new column highlighted, and the two ALTER TABLE statements waiting to be applied">
</picture>

### Turn a CSV file into a table

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/import-dark.png">
  <img src="docs/screenshots/import-light.png" alt="Importing suppliers.csv into a new table: suggested column types, a primary key, and the CREATE TABLE and COPY statements that will run">
</picture>

### Run SQL in tabs, and tidy it with Format

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/sql-dark.png">
  <img src="docs/screenshots/sql-light.png" alt="The SQL editor in its own tab, with a neatly formatted query, its results below, and saved queries and history on the right">
</picture>

### See where a slow query spends its time

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/explain-dark.png">
  <img src="docs/screenshots/explain-light.png" alt="An EXPLAIN ANALYZE plan drawn as a tree, with each step's share of the time">
</picture>

### Jump anywhere with <kbd>Ctrl</kbd>/<kbd>⌘</kbd> <kbd>K</kbd>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/palette-dark.png">
  <img src="docs/screenshots/palette-light.png" alt="The command palette, listing tables, saved queries and commands that match “or”">
</picture>

### Select cells, then right-click to copy, filter or change them

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/menu-dark.png">
  <img src="docs/screenshots/menu-light.png" alt="A block of selected cells with a right-click menu for copying, setting to NULL and deleting">
</picture>

### Open one row to read it in full

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/row-dark.png">
  <img src="docs/screenshots/row-light.png" alt="One book's details in a dialog, with every column on its own line and JSON laid out for reading">
</picture>

### Keep every server in one place, with production clearly marked

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/connections-dark.png">
  <img src="docs/screenshots/connections-light.png" alt="The connections page with three saved servers, the production one marked in red and one that connects through SSH">
</picture>

### Reach a private server through SSH

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/ssh-dark.png">
  <img src="docs/screenshots/ssh-light.png" alt="A connection that goes through an SSH server, with the server’s key fingerprint shown and a button to trust it">
</picture>

### Share a connection, not its password

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/share-dark.png">
  <img src="docs/screenshots/share-light.png" alt="Sharing a connection: one person can read and write, another can only read, and a third has no access">
</picture>

### See who did what

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/activity-dark.png">
  <img src="docs/screenshots/activity-light.png" alt="The activity log, listing sign-ins, sharing changes, edits, downloads and the kinds of SQL that ran">
</picture>

## Install

You need Docker with Compose. Tusk is one container, and keeps its own data in
SQLite on a volume.

```sh
git clone https://github.com/jasoncartwright/tusk.git
cd tusk
cp .env.example .env
docker compose build
docker compose run --rm tusk keys >> .env
```

The last command adds two secret keys to `.env`. Now edit
`.env` to set `TUSK_USERNAME` and `TUSK_PASSWORD` (at least 12 characters).
Then start Tusk:

```sh
docker compose up -d
```

Tusk listens on `127.0.0.1:8000` only, and expects HTTPS in front of it.

- **To reach it from other devices,** use a VPN or Tailscale, never the open
  internet. With Tailscale on the server, run `tailscale serve --bg 8000`. Then
  add the host name to `ALLOWED_HOSTS` and its `https://` address to
  `CSRF_TRUSTED_ORIGINS` in `.env`, and run `docker compose up -d` again.
- **To try it on your own computer,** set `TUSK_HTTPS=0` and open
  <http://localhost:8000>.

`TUSK_USERNAME` and `TUSK_PASSWORD` only create the first user, who is an
administrator. Change the
password later from the user menu, or with
`docker compose exec tusk tusk-entrypoint manage changepassword <name>`.

[`.env.example`](.env.example) lists every setting.

### Coolify, over Tailscale only

[`compose.coolify.yaml`](compose.coolify.yaml) runs Tusk next to a Tailscale
container, so it joins your tailnet as its own device at
`https://tusk.<tailnet>.ts.net` and publishes nothing on the host. In Coolify,
add an application from this repo with the Docker Compose build pack and
`/compose.coolify.yaml` as the compose file. Leave every domain empty, and set
the variables listed at the top of that file. Your tailnet needs MagicDNS and
HTTPS certificates turned on.

## Use it with other people

If you're the only user you can skip this: nothing about sharing shows up until
there's someone to share with.

- **Add people** under Users in the user menu. You get a link to send them,
  which works once, and they choose their own password. A new link also helps
  someone who forgot theirs.
- **There are two roles.** Members use their own connections and the ones shared
  with them. Administrators also manage users and read the activity log, which
  names everyone's connections, but can't open or change them.
- **Share a connection** from the connections page, with each person read-only or
  read and write. They never see its password or keys, and only you can change
  it. They sign in to the database as the same database user as you.
- **Everything else stays private:** tabs, drafts, saved queries, history and open
  transactions. A connection that asks for its password asks each person.
- **When someone leaves,** turn off "Can sign in", or delete them. Connections
  they shared then become yours, and nobody loses them.
- **The activity log** lists sign-ins, changes to users and connections, and what
  was run, edited, imported or downloaded. It names the kinds of statement, never
  the SQL or any rows. Looking at tables isn't logged. Entries are kept for a
  year; `TUSK_AUDIT_DAYS` changes that.
- **Limit where connections can go** with `TUSK_ALLOWED_NETWORKS` in `.env`, for
  example `10.0.0.0/8`. Otherwise anyone who can sign in can use Tusk to reach
  whatever its server can.

## Look after it

**Back up `FIELD_ENCRYPTION_KEY` separately from the data volume.** Without it,
saved database passwords can't be read.

**Update** with `git pull && docker compose up -d --build`. Database changes
are applied when Tusk starts.

**Change the encryption key** by putting a new key first in
`FIELD_ENCRYPTION_KEY`, with the old one after a comma. Then run:

```sh
docker compose up -d
docker compose exec tusk tusk-entrypoint manage rotate_encryption_key
```

Remove the old key from `.env` and run `docker compose up -d` once more.

## Good to know

- **Editing needs a primary key.** Tables without one, and views, can only be
  changed from the SQL editor. If someone else changed a row after you loaded
  it, nothing is saved and Tusk tells you which row.
- **Changing a table needs its owner.** Views, functions, types and sequences
  show their DDL but can only be changed from the SQL editor.
- **Read-only is a safety net, not a wall.** Postgres refuses ordinary writes,
  but a superuser has ways around that. If a connection must never change
  anything, use a Postgres role that can only read.
- **Limits.** A query shows up to 10,000 rows (downloads have no limit) and
  stops after 60 seconds. An open transaction left idle for 10 minutes is
  rolled back. History keeps 90 days, with passwords in `CREATE ROLE` and
  `ALTER ROLE` hidden. All of these can be changed in `.env`.
- **Checking the server's certificate.** Choose "Verify CA and host name" as
  the SSL mode. If your provider uses its own CA, paste its certificate under
  "Root certificate".

## Security

Tusk has mandatory sign-in with a limit on failed attempts, and signs you out
after 30 minutes idle or 12 hours in total. Saved database passwords are
encrypted with AES-256-GCM, and the key is kept outside the database. A strict
Content-Security-Policy blocks inline scripts, and the container runs as a
non-root user on a read-only file system.

[SECURITY.md](SECURITY.md) explains what Tusk does and doesn't protect against,
and how to report a problem privately.

## Develop

You need Python 3.13 and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
export DEBUG=1 TUSK_HTTPS=0
uv run python manage.py generate_keys        # copy the FIELD_ENCRYPTION_KEY value
export FIELD_ENCRYPTION_KEY=...
uv run python manage.py migrate
uv run python manage.py createsuperuser
uv run uvicorn config.asgi:application --reload
```

```sh
uv run pytest                 # tests that need no Postgres server
scripts/test-pg-matrix.sh     # everything, against Postgres 14 to 18 in Docker
```

[CLAUDE.md](CLAUDE.md) holds the code conventions and the security rules that
every change follows.

## Licence

[MIT](LICENSE). The bundled [htmx](tusk/static/tusk/js/htmx.LICENSE),
[CodeMirror](tusk/static/tusk/vendor/codemirror.LICENSE) and
[sql-formatter](tusk/static/tusk/vendor/sql-formatter.LICENSE) keep their own
licences.
