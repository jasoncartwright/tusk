# Security

Tusk holds database passwords and runs SQL, so security reports are very
welcome.

## Reporting a problem

Please don't open a public issue. Use GitHub's private form instead:
[report a vulnerability](https://github.com/jasoncartwright/tusk/security/advisories/new).
Say which version or commit you tested, how to reproduce the problem and what
an attacker could do with it.

Fixes go to the `main` branch. Older versions don't get separate fixes.

## What Tusk protects against

- Someone who can reach Tusk but can't sign in.
- Another website you visit while signed in to Tusk. It must not be able to
  run SQL, change anything or read your data.
- Hostile values in a database: names, comments and rows are never trusted.
- Someone who gets a copy of Tusk's data volume, but not
  `FIELD_ENCRYPTION_KEY`. Saved passwords and private keys stay encrypted. Query
  history, saved queries and connection details such as host names are not
  encrypted.

- Someone between Tusk and an SSH server. Tusk shows the server's key before
  signing in for the first time, and refuses to sign in if it changes.

## What it doesn't

- **The signed-in user.** They can run any SQL their database role allows.
- **Read-only connections used with a powerful role.** Postgres refuses
  ordinary writes, but a read-only transaction doesn't stop everything. A
  superuser can still run `COPY … TO PROGRAM`, for example, and functions such
  as `dblink` can write through a second connection. If a connection must
  never change anything, give it a Postgres role that can only read.
- **The server it runs on.** Anyone with root there can read the encryption
  key and the running process.
- **The open internet.** Run Tusk behind a VPN or Tailscale.
