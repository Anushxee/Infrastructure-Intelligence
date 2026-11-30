# Setup - from a clean machine to a running platform

Time: about 10 minutes. Cost: nothing (free, open-source components only). If you only want to *see* it work, do **Path A**; use **Path B** to understand every step.

## What you need

| Need | Version | Why | Free option |
|---|---|---|---|
| Python | 3.12 or newer | the platform and the intelligence engines | python.org / your package manager |
| PostgreSQL | 16 (14+ should work; 16 is what is tested) | the single source of truth | OS package, or `docker run postgres:16` |
| Git | any | to clone | |
| Redis | 6+ (optional) | push wake-ups; without it the WebSocket polls the DB every 2 s | OS package or `docker run redis:7` |
| Chromium via Playwright | optional | only for the browser tests | installed by `--with-browser` |
| Docker | optional | only as a way to run PostgreSQL / Redis | |

Supported and tested: Linux (the suite was run on a Linux container). macOS should work with Homebrew packages; Windows: use WSL2. These two were not tested here.

## Path A - one command

```bash
git clone <this repo> infrastructure-intelligence && cd infrastructure-intelligence
scripts/setup/bootstrap.sh            # add --with-browser to run the browser tests, --docker-postgres if you have no local PostgreSQL
source .venv/bin/activate
make demo
```

`bootstrap.sh` is idempotent (safe to re-run) and prints a ✔ / ✘ line for every step. `scripts/setup/bootstrap.sh --check` (or `make doctor`) only reports and changes nothing.

## Path B - step by step

### 1. Get the code
```bash
git clone <this repo> infrastructure-intelligence
cd infrastructure-intelligence
```

### 2. Python environment
```bash
python3 --version                      # must say 3.12 or newer
python3 -m venv .venv
source .venv/bin/activate              # Windows (WSL2): same
pip install -r requirements-dev.txt    # fastapi, uvicorn, psycopg, jsonschema, pytest, playwright ...
```
Debian/Ubuntu without `venv`: `sudo apt install python3-venv`.

### 3. PostgreSQL
The platform expects, by default, role `ii` / password `ii` and a database `ii_dev` on `127.0.0.1:5432` (see `.env.example`). The tests also create and drop throw-away databases, so the role must be allowed to `CREATE DATABASE` (the dev role is a superuser - local development only).

**Option 1 - Docker (works everywhere):**
```bash
docker run -d --name ii-postgres -e POSTGRES_USER=ii -e POSTGRES_PASSWORD=ii -e POSTGRES_DB=ii_dev -p 127.0.0.1:5432:5432 postgres:16
```
**Option 2 - Debian/Ubuntu package:**
```bash
sudo apt install postgresql-16
bash scripts/setup/ensure_postgres.sh   # starts the cluster and creates role ii + database ii_dev
```
**Option 3 - macOS:** `brew install postgresql@16 && brew services start postgresql@16`, then
`psql postgres -c "CREATE ROLE ii LOGIN SUPERUSER PASSWORD 'ii'" -c "CREATE DATABASE ii_dev OWNER ii"`.

Check: `pg_isready -h 127.0.0.1` prints `accepting connections`.

Using a different server? Export `DATABASE_URL=postgresql://user:pass@host:port/dbname` and `II_TEST_PG_ADMIN_URL=postgresql://user:pass@host:port/postgres`.

### 4. Configuration
```bash
cp .env.example .env     # the values are FAKE dev defaults
```
The scripts and `make` targets that need configuration set sensible dev values themselves; `.env` documents every variable (`DATABASE_URL`, `II_API_TOKENS`, `II_OTEL_TOKEN`, `REDIS_URL`, `II_ACTIONS_MODE`, the security limits). Keep `II_OTEL_TOKEN` equal to a token with role `service` in `II_API_TOKENS`. Before any shared use, generate your own tokens:
```bash
python3 -c "import secrets;print(secrets.token_urlsafe(24))"
```
and read [docs/security/README.md](security/README.md) (request signing for machine callers, rate limits).

### 5. Create the schema
```bash
python3 scripts/setup/migrate.py        # applies 0001 ... 0009; prints what it applied, or "nothing (up to date)"
```

### 6. (Optional) Redis for push updates
```bash
redis-server &                          # or: docker run -d -p 127.0.0.1:6379:6379 redis:7
export REDIS_URL=redis://localhost:6379/0
```
Skip it and everything still works: the WebSocket polls PostgreSQL every `II_WS_POLL_SECONDS` (default 2). `GET /api/meta/realtime` tells you which mode is active.

### 7. (Optional) Chromium for the browser tests
```bash
python3 -m playwright install chromium        # Linux may also need: python3 -m playwright install-deps chromium
```

### 8. Verify
```bash
make demo                      # 25 automated checks against a private throw-away database -> "Result: 25/25 checks passed"
make ui                        # API + UI on http://127.0.0.1:8000/ui  (Ctrl-C to stop)
curl -s http://127.0.0.1:8000/health      # {"status":"ok",...}
make test                      # the whole suite (~14 minutes with browser + Redis tests)
```
For a stricter run that fails instead of skipping when something is missing:
`II_REQUIRE_DB=1 II_REQUIRE_BROWSER=1 make test`.


### Docker deployment with both demo applications

For the integrated three-project stack, use the root Compose coordinator after configuring `.env`:

```bash
make stack-up
make stack-status
```

The root project starts PostgreSQL, Redis, the Incident Platform API and the OTLP bridge. The coordinator then starts Nimbus Store and TaskFlow on the shared `ii-platform` network. The bridge retries unavailable app targets until they start; it scrapes all six `/metrics` endpoints and exports normalized observations to the API. Confirm persistence after the first scrape interval:

```bash
curl -s -H "Authorization: Bearer $II_VIEWER_TOKEN" "http://127.0.0.1:8000/api/telemetry/metrics?limit=20"
```

The example `.env` does not define `II_VIEWER_TOKEN`; use the viewer token value from your own `II_API_TOKENS` JSON. Stop the stack with `make stack-down` (named database volumes are preserved).

## Running the API yourself
```bash
export DATABASE_URL=postgresql://ii:ii@127.0.0.1:5432/ii_dev
export II_API_TOKENS='{"<viewer-token-16+chars>":{"actor":"vera","role":"viewer"},"<responder-token>":{"actor":"riya","role":"responder"},"<admin-token>":{"actor":"ada","role":"admin"},"<service-token>":{"actor":"intelligence-engine","role":"service"}}'
export PYTHONPATH=shared/python:services/intelligence-engine:services/incident-platform
python3 -m uvicorn --factory ii_platform.api.app:create_app --host 127.0.0.1 --port 8000
```
Roles: **viewer** reads; **responder** also changes status, comments, tasks, requests actions; **admin** also approves actions, starts/recovers scenario runs, reads security events; **service** ingests events (and nothing else). The server checks the role on every request; the UI only hides buttons.

## Operating notes
* **Actions mode.** `II_ACTIONS_MODE=dry_run` (default) records the exact command that *would* run and changes nothing. `live` runs approved mutating actions against the local Docker stack; it has not been verified on a clean machine - leave it off unless you are testing that deliberately.
* **Resetting.** `python3 scripts/setup/migrate.py --reset --yes` drops all data in `DATABASE_URL`. There is no undo.
* **Ports.** API 8000 (`PORT=...` for `make ui`), PostgreSQL 5432, Redis 6379.
* **Stopping.** Ctrl-C the API; `docker stop ii-postgres` if you used Docker.

If something fails, go to [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

### Inspect live anomaly detection (Stage 29)

After the API has applied migration 0009 and the bridge has persisted telemetry, the API's background worker evaluates eligible observed metrics every 15 seconds by default. Check its durable episode view with a viewer/responder/admin token:

```bash
curl -s -H "Authorization: Bearer $II_VIEWER_TOKEN" "http://127.0.0.1:8000/api/detection/status"
```

The worker requires at least the configured baseline samples before it can classify an anomaly. It excludes simulation telemetry, and missing data is not a normal/recovered state. Disable it for debugging with `II_LIVE_DETECTION_ENABLED=false`; change its poll interval with `II_LIVE_DETECTION_INTERVAL_S` (minimum five seconds).

### Inspect live correlation and RCA (Stage 30)

The background worker processes open incidents that have `ANOMALY_DETECTED` events but no `RCA_RESULT`. It adds a correlation event, ensures cited evidence is attached, then records a deterministic RCA result. Inspect the incident timeline in the Incident Room or use the authenticated incident detail API. Set `II_LIVE_RCA_ENABLED=false` to disable the worker; `II_LIVE_RCA_INTERVAL_S` controls its poll interval (minimum 5 seconds). If runtime topology discovery is not available, the RCA result explicitly lists topology as missing and cannot claim `CONFIDENT`.
