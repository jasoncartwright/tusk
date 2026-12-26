#!/bin/sh
# Tusk container entry point.
#   serve          migrate, create the user from TUSK_USERNAME/TUSK_PASSWORD
#                  if none exists, then run the ASGI server (default)
#   keys           print a fresh SECRET_KEY and FIELD_ENCRYPTION_KEY
#   manage <args>  run a Django management command
set -eu

case "${1:-serve}" in
  serve)
    python manage.py check --deploy --fail-level ERROR
    python manage.py migrate --noinput
    python manage.py ensure_user
    # One worker on purpose: target-database pools and pinned editor
    # transactions live in this process's memory.
    # No access log: table filters travel in URLs, and logs never hold query
    # text or row values.
    exec uvicorn config.asgi:application \
      --host 0.0.0.0 --port "${PORT:-8000}" \
      --workers 1 --no-server-header --no-access-log --proxy-headers \
      --timeout-graceful-shutdown 10 --lifespan off
    ;;
  keys)
    SECRET_KEY=unused FIELD_ENCRYPTION_KEY=unused exec python manage.py generate_keys
    ;;
  manage)
    shift
    exec python manage.py "$@"
    ;;
  *)
    exec "$@"
    ;;
esac
