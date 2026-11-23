#!/bin/sh
# Run the whole test suite against Postgres 14 to 18 in Docker.
#   scripts/test-pg-matrix.sh            start servers, test, leave them running
#   scripts/test-pg-matrix.sh --down     stop the servers afterwards
# Extra arguments go to pytest, e.g. scripts/test-pg-matrix.sh -k read_only
set -eu
cd "$(dirname "$0")/.."

down=0
if [ "${1:-}" = "--down" ]; then down=1; shift; fi

docker compose -f compose.test.yaml up -d --wait

urls=""
for v in 14 15 16 17 18; do
  urls="${urls}${urls:+,}${v}=postgresql://postgres:postgres@127.0.0.1:54${v}/postgres"
done

status=0
TUSK_TEST_PG_URLS="$urls" TUSK_REQUIRE_PG=1 uv run pytest "$@" || status=$?

if [ "$down" = 1 ]; then docker compose -f compose.test.yaml down -v; fi
exit "$status"
