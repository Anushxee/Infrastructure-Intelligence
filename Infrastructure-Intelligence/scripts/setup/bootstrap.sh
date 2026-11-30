#!/usr/bin/env bash
# Clean-machine setup for Infrastructure Intelligence (free tier only: Python packages, PostgreSQL, optional Chromium for browser tests).
#   scripts/setup/bootstrap.sh                 # venv + dependencies + .env + PostgreSQL + migrations + smoke check
#   scripts/setup/bootstrap.sh --check         # change nothing; report what is present / missing
#   scripts/setup/bootstrap.sh --with-browser  # also install Playwright's Chromium (needed for the browser tests)
#   scripts/setup/bootstrap.sh --docker-postgres   # no local PostgreSQL? run the official postgres:16 image in Docker (container ii-postgres)
#   scripts/setup/bootstrap.sh --no-db         # skip the database steps
# Safe to re-run: every step checks first. Nothing here needs sudo, an account, a key or a paid service (the one exception: your OS package manager,
# if you choose to install PostgreSQL that way - see docs/SETUP.md).
set -uo pipefail
cd "$(dirname "$0")/../.."
CHECK=0; BROWSER=0; DOCKERPG=0; NODB=0
for a in "$@"; do case "$a" in --check) CHECK=1;; --with-browser) BROWSER=1;; --docker-postgres) DOCKERPG=1;; --no-db) NODB=1;; -h|--help) sed -n 2,9p "$0"; exit 0;; *) echo "unknown option $a (try --help)"; exit 2;; esac; done
ok(){ printf '  \033[32m✔\033[0m %s\n' "$*"; }; bad(){ printf '  \033[31m✘\033[0m %s\n' "$*"; FAIL=1; }; note(){ printf '  \033[33m!\033[0m %s\n' "$*"; }; step(){ printf '\n\033[1m%s\033[0m\n' "$*"; }
FAIL=0
# Read the host-side PostgreSQL settings from .env without sourcing it as shell code.
# The Compose stack publishes PostgreSQL on II_POSTGRES_PORT (15434 by default),
# not the container's internal 5432 port. POSTGRES_* are the credentials used
# when the persistent volume was initialized; do not recreate or reset that volume.
DB_URL="$(python3 - <<'PYDB'
from pathlib import Path
from urllib.parse import quote

values = {}
path = Path(".env")
if path.is_file():
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
user = values.get("POSTGRES_USER", "ii")
password = values.get("POSTGRES_PASSWORD", "ii-local-only-change-me")
database = values.get("POSTGRES_DB", "ii_dev")
port = values.get("II_POSTGRES_PORT", "15434")
print(f"postgresql://{quote(user, safe='')}:{quote(password, safe='')}@127.0.0.1:{port}/{quote(database, safe='')}")
PYDB
)" || exit 1
# Use the repository's host-side settings consistently for checks and migrations.
export DATABASE_URL="$DB_URL"

step "1. Python 3.12+"
PY="${PYTHON:-python3}"
if command -v "$PY" >/dev/null && "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3,12) else 1)'; then ok "$($PY --version) ($(command -v $PY))"
else bad "Python 3.12 or newer not found (set PYTHON=/path/to/python3.12). Install: https://www.python.org/downloads/ or your package manager."; fi
"$PY" -c 'import venv, ensurepip' 2>/dev/null && ok "venv + pip available" || bad "python venv/ensurepip missing (Debian/Ubuntu: sudo apt install python3-venv)"

step "2. Python packages (isolated in .venv)"
if [ -d .venv ] && .venv/bin/python -c 'import fastapi, psycopg, uvicorn, jsonschema, pytest' 2>/dev/null; then ok ".venv present with all runtime + test packages"
elif [ $CHECK = 1 ]; then bad ".venv missing or incomplete (run without --check)"
elif [ $FAIL = 0 ]; then
  [ -d .venv ] || "$PY" -m venv .venv || bad "could not create .venv"
  .venv/bin/python -m pip install --quiet --upgrade pip && .venv/bin/python -m pip install --quiet -r requirements-dev.txt && ok "installed requirements-dev.txt into .venv" || bad "pip install failed (network? see docs/TROUBLESHOOTING.md)"
fi
VPY=$([ -x .venv/bin/python ] && echo .venv/bin/python || echo "$PY")

step "3. Configuration (.env)"
if [ -f .env ]; then ok ".env exists (not touched)"
elif [ $CHECK = 1 ]; then note ".env missing - optional; defaults from .env.example apply to the scripts that need none"
else cp .env.example .env && ok "created .env from .env.example (FAKE dev values - replace the tokens before sharing the host)"; fi

if [ $NODB = 0 ]; then
step "4. PostgreSQL 16 (the single source of truth)"
if "$VPY" - <<'PYE' 2>/dev/null
import os, psycopg
psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=3).close()
PYE
then ok "reachable using .env PostgreSQL settings (${DATABASE_URL#*@})"
elif [ $CHECK = 1 ]; then bad "PostgreSQL not reachable using .env PostgreSQL settings (${DATABASE_URL#*@})"
elif [ $DOCKERPG = 1 ]; then
  if command -v docker >/dev/null && docker info >/dev/null 2>&1; then
    docker start ii-postgres >/dev/null 2>&1 || docker run -d --name ii-postgres -e POSTGRES_USER=ii -e POSTGRES_PASSWORD=ii -e POSTGRES_DB=ii_dev -p 127.0.0.1:5432:5432 postgres:16 >/dev/null || bad "docker run failed"
    for _ in $(seq 1 40); do "$VPY" -c 'import psycopg;psycopg.connect("postgresql://ii:ii@127.0.0.1:5432/postgres",connect_timeout=2).close()' 2>/dev/null && break; sleep 1; done
    "$VPY" -c 'import psycopg;psycopg.connect("postgresql://ii:ii@127.0.0.1:5432/postgres",connect_timeout=2).close()' 2>/dev/null && ok "postgres:16 container 'ii-postgres' is up" || bad "container started but PostgreSQL does not answer"
  else bad "--docker-postgres needs a running Docker daemon"; fi
elif command -v pg_ctlcluster >/dev/null || command -v pg_isready >/dev/null; then
  bash scripts/setup/ensure_postgres.sh && ok "local PostgreSQL started and role/database ensured" || bad "could not start the local cluster (see docs/SETUP.md, 'Database')"
else bad "no PostgreSQL found. Install PostgreSQL 16 (docs/SETUP.md) or re-run with --docker-postgres"; fi

step "5. Database migrations"
if [ $CHECK = 1 ]; then note "skipped in --check"
elif [ $FAIL = 0 ]; then "$VPY" scripts/setup/migrate.py && ok "migrations applied to $(echo "$DATABASE_URL" | sed 's#.*@##')" || bad "migration failed"; fi
fi

if [ $BROWSER = 1 ]; then
step "6. Chromium for the browser tests (Playwright, free)"
if [ $CHECK = 1 ]; then note "skipped in --check"
elif [ $FAIL = 0 ]; then "$VPY" -m playwright install chromium >/dev/null 2>&1 && ok "Chromium installed" || bad "playwright install chromium failed (Linux may also need: playwright install-deps)"; fi
fi

step "Optional"
command -v redis-server >/dev/null && ok "redis-server found (realtime push enabled when REDIS_URL is set)" || note "redis-server not found - fine: the WebSocket then polls PostgreSQL every 2 s"
command -v node >/dev/null && ok "node found (only used for JS syntax checks)" || note "node not found - fine"

step "Result"
if [ $FAIL = 0 ]; then ok "ready. Next:"; cat <<'N'
     source .venv/bin/activate
     make demo            # 2-minute automated end-to-end demo (needs nothing else running)
     make ui              # API + web UI on http://127.0.0.1:8000/ui   (docs/DEMO.md)
     make test            # the full suite
N
else bad "not ready - fix the ✘ items above, then re-run (the script is idempotent). Help: docs/TROUBLESHOOTING.md"; fi
exit $FAIL
