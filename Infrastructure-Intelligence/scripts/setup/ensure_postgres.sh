#!/bin/bash
# Local-dev helper: make sure a local PostgreSQL (apt, cluster 16/main) is accepting connections; start it if not.
# Not needed when you use the Docker Compose Postgres. Exit code 0 only when the database is really reachable.
ensure_role() {  # fresh cluster: create the dev role/db from .env.example (local dev only)
  PGPASSWORD=ii psql -h 127.0.0.1 -U ii -d postgres -qc "select 1" >/dev/null 2>&1 && return 0
  (su postgres -c "psql -qc \"CREATE ROLE ii LOGIN SUPERUSER PASSWORD 'ii'\" -c 'CREATE DATABASE ii_dev OWNER ii'" 2>&1 || sudo -n -u postgres psql -qc "CREATE ROLE ii LOGIN SUPERUSER PASSWORD 'ii'" -c 'CREATE DATABASE ii_dev OWNER ii' 2>&1) | tail -1
}
if pg_isready -q -h 127.0.0.1; then ensure_role; echo "postgres: up"; exit 0; fi
echo "postgres: down - starting local cluster"
(pg_ctlcluster 16 main start 2>&1 || sudo -n pg_ctlcluster 16 main start 2>&1) | tail -2
for _ in $(seq 1 20); do pg_isready -q -h 127.0.0.1 && { ensure_role; echo "postgres: up"; exit 0; }; sleep 1; done
echo "postgres: STILL DOWN" >&2; exit 1
