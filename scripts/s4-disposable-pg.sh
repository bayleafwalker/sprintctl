#!/usr/bin/env bash
# Creates a new local-only temporary cluster; does not use any DSN or credential.
set -euo pipefail
: "${PG_BIN:?set path to exact PostgreSQL 16 bin directory}"
: "${PYTHON:?set path to test environment Python with psycopg and pytest}"
pg_bin=$PG_BIN
test_python=$PYTHON
# libpq ambient PG* variables can redirect otherwise explicit connections.
while IFS= read -r name; do unset "$name"; done < <(compgen -e | grep '^PG' || true)
case "$("$pg_bin/postgres" --version)" in
  "postgres (PostgreSQL) 16."*) ;;
  *) echo "historical-import: PostgreSQL major 16 required" >&2; exit 2 ;;
esac
root=$(mktemp -d /tmp/sprintctl-s4-pg-XXXXXX)
chmod 700 "$root"
mkdir -m700 "$root/sock"
"$pg_bin/initdb" -D "$root/data" -U pgadmin_s4_disposable --auth-local=trust --auth-host=reject --no-locale -E UTF8 >"$root/init.log"
"$pg_bin/pg_ctl" -D "$root/data" -l "$root/server.log" -o "-k $root/sock -c listen_addresses='' -p 55483" start >/dev/null
trap '"$pg_bin/pg_ctl" -D "$root/data" -m fast stop >/dev/null; rm -rf "$root"' EXIT
env -i PATH="$PATH" HOME="$root" LANG=C.UTF-8 LC_ALL=C.UTF-8 \
  SPRINTCTL_S4_DISPOSABLE_ROOT="$root" SPRINTCTL_S4_PG_BIN="$pg_bin" PYTHONPATH="$PWD" \
  ${SPRINTCTL_S4_REHEARSAL_INPUT:+SPRINTCTL_S4_REHEARSAL_INPUT="$SPRINTCTL_S4_REHEARSAL_INPUT"} \
  "$test_python" -m pytest -q tests/test_historical_import_pg.py tests/test_s4_shard_rehearsal_pg.py tests/test_s4_shard_import_pg.py "$@" | tee "$root/pytest.log"
if ! grep -Eq '\b[1-9][0-9]* passed\b' "$root/pytest.log" \
   || grep -Eq '\b[0-9]+ (skipped|deselected)\b' "$root/pytest.log"; then
  echo "historical-import: expected passing complete owner suite with zero skips or deselections" >&2
  exit 1
fi
