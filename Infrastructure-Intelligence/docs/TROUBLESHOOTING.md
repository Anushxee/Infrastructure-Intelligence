# Troubleshooting

Start with `make doctor` (= `scripts/setup/bootstrap.sh --check`): it checks Python, packages, `.env`, PostgreSQL and optional tools and changes nothing.

| Symptom | Cause | Fix |
|---|---|---|
| `PostgreSQL is not reachable` / `Connection refused` on 5432 | PostgreSQL is not running (this also happens after a container or laptop restart) | `bash scripts/setup/ensure_postgres.sh` (local cluster) or `docker start ii-postgres` or `scripts/setup/bootstrap.sh --docker-postgres`. Check with `pg_isready -h 127.0.0.1`. |
| `password authentication failed for user "ii"` | The role/password differ from the defaults `ii`/`ii` | Create the role (`CREATE ROLE ii LOGIN SUPERUSER PASSWORD 'ii'`) or export `DATABASE_URL` **and** `II_TEST_PG_ADMIN_URL` for your own credentials. |
| `permission denied to create database` in tests or `make demo` | The role cannot `CREATE DATABASE`; tests and the demo use throw-away databases | Use a role with `CREATEDB` (the dev role is a superuser, local only). |
| `python: No module named ...` / `ImportError: ii_platform` | venv not active, or `PYTHONPATH` unset | `source .venv/bin/activate`. `make` targets and the scripts set `PYTHONPATH` themselves; when running Python by hand: `export PYTHONPATH=shared/python:services/intelligence-engine:services/incident-platform`. |
| `Python 3.12 or newer not found` | Old system Python | Install 3.12+ and run `PYTHON=/path/to/python3.12 scripts/setup/bootstrap.sh`. |
| `venv/ensurepip missing` | Debian/Ubuntu split packages | `sudo apt install python3-venv` |
| `pip install` fails / hangs | No network or a proxy | Set `HTTPS_PROXY`; only package registries are needed. Re-run; the bootstrap is idempotent. |
| `externally-managed-environment` | Installing into the system Python | Use the venv (the bootstrap does). |
| UI loads but every page says `401` / "set your API token" | No token in Settings, or the wrong one | Open **Settings** and paste a token from the server's `II_API_TOKENS`. The token is kept in `sessionStorage` - closing the tab forgets it. |
| UI shows `API unreachable` | API not running or a different port | `make ui` (port 8000; `PORT=8011 make ui` to change). |
| `403 FORBIDDEN` on start run / approve / status | Your role is too low | Use an admin / responder token. The UI disables those buttons but the server is the authority. |
| `400 INVALID_IDEMPOTENCY_KEY` | A write without a valid `Idempotency-Key` | 8-128 characters of `A-Za-z0-9_.:-`. |
| `409 VERSION_CONFLICT` | Someone changed the incident first | Re-read it and retry with the new `expected_version`. |
| `409 INVALID_TRANSITION` / `GUARD_FAILED` on RESOLVED | By design: resolving needs RECOVERY_VERIFY **and** verified recovery evidence recorded after entering it | Move through the legal states, run recovery, then resolve. `GET /api/incidents/{id}/recovery` says what is blocking. |
| `429 RATE_LIMITED` | Per-actor budget for 60 s (e.g. 30 heavy requests/min) | Wait `Retry-After` seconds. Tune with `II_RATE_*` (never disable on a shared host). |
| `401 SIGNATURE_*` / `REPLAY_REJECTED` | A principal with signing keys sent an unsigned / stale / reused request | Sign every request; keep clocks within ±300 s; use a fresh nonce each time ([security guide](security/README.md)). |
| `make ui` says `address already in use` | Another process on 8000 | `PORT=8011 make ui`, or stop the other process. |
| Browser tests skip / `playwright missing` | Playwright or Chromium not installed | `pip install -r requirements-dev.txt && python3 -m playwright install chromium` (Linux: also `python3 -m playwright install-deps chromium`). `II_REQUIRE_BROWSER=1` turns a skip into a failure. |
| Realtime tests skip | `redis-server` not installed | Install Redis, or accept the skip: the platform runs without it (WebSocket polls the DB). |
| A scenario run is stuck `INJECTING` or ends `FAILED` / `EXPIRED` | Run budget exceeded or the pipeline raised | `GET /api/scenario-runs/{id}` shows `status` and `result.note`; a run expires on its own. Start a new one. |
| Overview shows "overdue" for a scenario incident | Scenario incidents run on a **simulated** clock; the deadline is judged against server time | Expected; see the note on the Overview. |
| Demo leaves databases behind (`ii_demo_*`) | The demo was killed with `kill -9` | `psql -h 127.0.0.1 -U ii postgres -c "DROP DATABASE \"ii_demo_...\" WITH (FORCE)"` (list: `\l`). A normal exit or Ctrl-C cleans up. |
| Start from zero | | `python3 scripts/setup/migrate.py --reset --yes` (**destroys all data** in `DATABASE_URL`). |

## Still stuck?
1. Run `make doctor` and keep its output.
2. Run the failing command again with `PYTHONDONTWRITEBYTECODE=1 python3 -X dev ...` for full tracebacks.
3. API server messages: the terminal running `make ui`. Security events (rate limits, bad signatures): `GET /api/security/events` (admin).
4. Open an issue with: OS, `python3 --version`, `pg_isready` output, the failing command and its full output.
