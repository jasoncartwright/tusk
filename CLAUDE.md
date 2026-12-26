# Tusk

Tusk is a self-hosted web client for PostgreSQL, for one person or a small
team, built with Django. It borrows the everyday workflow of native clients (connect, browse,
query, edit rows) with its own name and look. This file holds the rules for
working in the code.

## Baseline target

This project's Baseline target is **Baseline Widely available**.

- Use features that are Baseline Widely available freely.
- Newer features (Newly available or Limited availability), such as CSS
  anchor positioning, customizable `<select>`, `scheduler.yield()` or the
  `setHTML()` sanitizer, are allowed only as progressive enhancement: wrap
  them in `@supports` / feature detection so the page still works without
  them. Load polyfills conditionally, never unconditionally.
- Volatile features and origin trials are off.

## Frontend: Chrome's Modern Web Guidance

The UI follows [Chrome's Modern Web Guidance](https://developer.chrome.com/docs/modern-web-guidance):
reach for built-in HTML and CSS before JavaScript. The guidance's Claude Code
plugin (`modern-web-guidance@googlechrome`) is enabled in
`.claude/settings.json`; use its skills when writing templates, CSS or JS.

- Server-rendered Django templates + HTMX for navigation, forms and partial
  updates. JavaScript only in small islands (the SQL editor and the data grid,
  from phases 3 and 2). No SPA framework, no build step needed at runtime.
- Modals are `<dialog>` with `showModal()`; menus and pickers use the
  `popover` attribute with `popovertarget`; disclosures use
  `<details>`/`<summary>`. Position menus with CSS anchor positioning inside
  `@supports`, with a plain fallback. Dialogs open with invoker commands
  (`commandfor`/`command`); `tusk/static/tusk/js/tusk.js` polyfills them.
- `<button>` for actions, `<a>` only for navigation; `type="button"` on
  non-submit buttons.
- Theme follows the OS: `color-scheme: light dark` and `light-dark()` tokens
  on `:root` in `tusk/static/tusk/css/tusk.css`. Add colours as tokens, never
  as one-off values.
- Accessibility: one `<h1>` per page, landmarks (`header`, `nav`, `main`),
  every control labelled (`<label for>`), hints and errors linked with
  `aria-describedby`, visible `:focus-visible` at 3:1 contrast or better, no
  positive `tabindex`, never disable zoom.
- Performance: INP is the main metric. Keep handlers short, batch DOM reads
  before writes, and yield in long loops. Big grids use
  `content-visibility: auto` on row groups.
- Forms render through `tusk/templates/_field.html` (Django's field group),
  which puts the label, hint and errors above the input.

## Security rules (this app is a remote SQL shell)

- Every view requires login (`LoginRequiredMiddleware`). Mark the rare public
  view with `@login_not_required` and justify it in review.
- **Who may use what.** Get a `ConnectionProfile` only from
  `tusk/connections/access.py`: `aget_usable` to use one, `get_owned` to change
  one or to send its saved secrets anywhere. Filter every other user-owned model
  by `owner`. Anything else is a 404. In-memory state (pools, editor sessions,
  tunnels, typed passwords, uploads) is keyed by the *user*, never just the
  profile. `tests/test_sharing.py` tries every connection URL as a stranger.
- When someone loses access, change the database first, then close what they have
  open with `connections.services.close` or `close_user`.
- Pages for administrators use `accounts.decorators.admin_required`. An
  administrator is a Django superuser, and gets no access to others' connections.
- Actions that change something, run SQL or take data out call
  `tusk.audit.services.record` / `arecord`, without SQL, row values or secrets.
- Tusk opens network connections only to what `core/pg/network.py` resolved, so
  that `TUSK_ALLOWED_NETWORKS` holds.
- **Database values are untrusted.** Never use `|safe` or `mark_safe` on table
  data, column names or comments. The strict CSP (`SECURE_CSP` in
  `config/settings.py`) allows no inline scripts, inline styles or eval: put
  code in static files and load them with `{% csp_nonce_attr %}`. Don't add
  `style=""` attributes.
- **SQL against target servers** goes through `tusk/core/pg/`, uses psycopg 3
  directly (never the ORM), and is built only with `psycopg.sql`
  (`Identifier`, `Literal`, placeholders). No f-strings or `%` formatting of
  SQL, ever. Add hostile-identifier tests for any new SQL builder.
- psycopg parses `%` placeholders across the whole query, even inside quoted
  names. In queries you execute, use `tusk.core.pg.compose.Ident` (it doubles
  `%`) instead of `sql.Identifier`, never put user text in `sql.Literal`, and
  always pass a parameter list, even `[]`. Plain `sql.Identifier` is only for
  SQL shown to the user (exports, previews).
- **The one exception is DDL**, which can't take parameters.
  `core/pg/structure.py` composes it with `Identifier` and `Literal`, shows
  that text, and runs exactly the same text through `compose.user_sql` with
  `[]` and `binary=True` (the extended protocol, so Postgres refuses a second
  command). SQL the user types into a field, such as a type or a default, must
  go through `structure.fragment`.
- The other statement that can't take parameters is `COPY`, in
  `core/pg/csvimport.py`. Psycopg doesn't undouble `%%` there, so it uses plain
  `Identifier` and passes no parameters. File values only ever travel as data.
- **SSH**: `core/pg/tunnel.py` checks the server's host key against the one the
  user trusted before it signs in. Never connect with an unknown or changed key,
  and never read the machine's own SSH config, agent or known hosts.
- Browse queries run in a `READ ONLY` transaction (`browse.read_only`); the
  raw WHERE box is the user's own SQL and relies on that.
- **Secrets** (passwords, SSH keys) are stored with
  `tusk.core.fields.EncryptedTextField` and are write-only: never render them
  back into a form, template, log line or error message.
- Logs never contain query text, row values or secrets.
- A URL alone never runs SQL the user didn't write in Tusk: the raw WHERE text
  only runs with the session's token (see `tusk/browser/params.py`). Parse
  browse parameters with `_parse_to_run` in any view that runs them.
- State changes use POST (or PATCH/DELETE via HTMX); CSRF is on, and
  `base.html` sends the token in `hx-headers`.
- Read-only connection profiles are enforced by Postgres
  (`default_transaction_read_only`), not just by hiding buttons.

## Layout

- `config/`: settings (all deploy options come from env vars, see
  `.env.example`), URLs, ASGI/WSGI.
- `tusk/core/`: shared services. `crypto.py` (AES-GCM), `fields.py`,
  `middleware.py`, `checks.py`, and `pg/` (target-server connections; no views).
- `tusk/accounts/`: login, logout, password change, session timeouts, login
  throttling, `ensure_user` command. `user_views.py` has the Users pages: new
  users and forgotten passwords get a one-time link (Django's reset tokens).
- `tusk/audit/`: the activity log (`AuditEvent`) and its page.
- `tusk/connections/`: saved connection profiles (`ConnectionProfile`), the
  connection form with URL paste and test button, "ask every time" passwords,
  and sharing (`ConnectionShare`, `access.py`). A read-only share sets `read_only`
  on the loaded profile, so everything that checks it applies.
- `tusk/browser/`: async views for databases, schemas, the table grid, row
  detail, exact count, export and row editing (`editing.py`). Names travel in the query string
  (`?db=&schema=&table=`), never the path. `core/pg/catalog.py` does the
  introspection, `core/pg/browse.py` the paging, filters and export, and
  `core/pg/pool.py` keeps one small pool per profile and database.
  `links.py` builds foreign key links: plain filter URLs plus a `from` token
  for the way back. Neither may ever carry the raw WHERE text, and views
  opened with `from` don't replace the table's remembered filters.
  Row edits are built and run by `core/pg/edit.py`: every statement is
  composed twice from the same parts, as display SQL (`Identifier`,
  `Literal`) for the preview and as an executed query (`Ident`,
  placeholders); saving re-plans and must match the previewed digest. Only
  tables with a primary key are editable; read-only profiles never are.
  The grid's editing island is `static/tusk/js/grid-edit.js`.
- `tusk/importer/`: CSV import into a table or a new one. `uploads.py` keeps the
  file in the temporary folder until it's imported, `core/pg/csvimport.py`
  reads it, guesses types and runs one transaction. As with structure changes,
  Import re-plans and must match the previewed digest.
- `tusk/tabs/`: `OpenTab`, the tables and queries open per connection and
  database. `sidebar_context` opens a table's tab; the query editor redirects to
  `?db=&tab=`, and each query tab has its own pinned connection. Typed text is a
  draft in the browser's `localStorage`; the server sees it when it's run or saved.
- `core/pg/tunnel.py`: one local listener per SSH tunnel, shared by the pools;
  the SSH connection opens on demand and closes when idle. `core/pg/certs.py`
  hands certificates and keys to libpq without leaving keys on disk.
- `tusk/sqlrunner/`: the query editor (async views), `SavedQuery` and
  `QueryHistory`. `core/pg/sqltext.py` splits and classifies the user's SQL,
  `core/pg/runner.py` runs it (one statement per message in pipeline mode,
  capped text results, EXPLAIN, export), and `core/pg/editor.py` keeps one
  pinned connection per browser session and query tab so `BEGIN`
  survives across runs. On read-only profiles every statement runs in a
  transaction Tusk opens `READ ONLY` and reads from first (see runner.py);
  keep that when changing the runner.
- `tusk/templates/`, `tusk/static/tusk/`: templates, CSS, vendored htmx and
  CodeMirror (`static/tusk/vendor/codemirror.js`, built from `frontend/`
  with `npm ci && npm run build`; the output is committed, so there is no
  Node at runtime). `vendor/sql-formatter.js` is built the same way and loads
  the first time Format is used. The editor glue is hand-written in
  `static/tusk/js/editor.js`. CodeMirror injects unlayered styles, so CSS
  that overrides it sits outside the cascade layers in `tusk.css`.
- `tusk/structure/`: the Structure and DDL pages, New table and Drop table
  (async views). `core/pg/ddl.py` reads indexes and constraints and writes the
  `CREATE` text; `core/pg/structure.py` turns a set of staged changes into
  statements and applies them in one transaction. Staged changes travel as JSON
  in the page's hidden `changes` field, so they are checked again on every
  request; nothing runs until Apply, which re-plans and must match the
  previewed digest. Only a table's owner can change it, and read-only profiles
  never can. Views, functions, types and sequences are shown, not edited.
- Every user-owned model gets an `owner` foreign key.

## Commands

```sh
uv sync                                   # install
uv run python manage.py generate_keys     # print SECRET_KEY / FIELD_ENCRYPTION_KEY
DEBUG=1 uv run python manage.py migrate
DEBUG=1 uv run python manage.py createsuperuser
DEBUG=1 TUSK_HTTPS=0 FIELD_ENCRYPTION_KEY=... uv run uvicorn config.asgi:application --reload

uv run pytest                             # unit tests (target-server tests skip)
scripts/test-pg-matrix.sh                 # full suite against Postgres 14 to 18 in Docker
uv run ruff check . && uv run ruff format .
docker compose up --build                 # run the production image locally
```

Tests use `config.settings_test`. Target-server tests take the `target_pg`
fixture and run once per server in `TUSK_TEST_PG_URLS` (see
`tests/conftest.py`). CI runs them against Postgres 14, 15, 16, 17 and 18.

## Conventions

- Python 3.13, Django 6.1, psycopg 3. Format and lint with ruff (config in
  `pyproject.toml`).
- One process, one uvicorn worker: target-database pools and pinned editor
  transactions live in process memory.
- Settings that operators may change are env vars read in `config/settings.py`
  via `tusk.core.env`, documented in `.env.example`.
- Write UI copy in plain, sentence-case English.
