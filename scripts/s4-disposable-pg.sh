#!/usr/bin/env bash
# Creates a new local-only temporary cluster; does not use any DSN or credential.
set -euo pipefail
: "${PG_BIN:?set path to exact PostgreSQL 16 bin directory}"
: "${PYTHON:?set path to test environment Python with psycopg and pytest}"
root=$(mktemp -d /tmp/sprintctl-s4-pg-XXXXXX)
chmod 700 "$root"
mkdir -m700 "$root/sock"
"$PG_BIN/initdb" -D "$root/data" --auth-local=trust --auth-host=reject --no-locale -E UTF8 >"$root/init.log"
"$PG_BIN/pg_ctl" -D "$root/data" -l "$root/server.log" -o "-k $root/sock -c listen_addresses='' -p 55483" start >/dev/null
trap '"$PG_BIN/pg_ctl" -D "$root/data" -m fast stop >/dev/null; printf "Disposable evidence: %s\n" "$root"' EXIT
env -u SPRINTCTL_URL -u SPRINTCTL_TEST_PG_URL -u PGPASSWORD -u PGHOST -u PGUSER -u PGDATABASE   SPRINTCTL_S4_DISPOSABLE_ROOT="$root" PYTHONPATH="$PWD" "$PYTHON" -m pytest -q tests/test_historical_import_pg.py "$@"
