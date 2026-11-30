# Stage 26 — unified local Compose deployment

## What changed

The repository now has a root `docker-compose.yml` and root `Dockerfile` for the Incident Platform API, its PostgreSQL 16 database, and Redis. The root Compose project creates the named `ii-platform` bridge network consumed as an external network by the independent Nimbus Store and TaskFlow Compose projects.

The new `scripts/demo/stack.sh` coordinates the three existing Compose projects:

1. Start Incident Platform PostgreSQL + Redis + API (the API image applies database migrations before starting Uvicorn).
2. Start Nimbus Store.
3. Start TaskFlow.

Shutdown occurs in reverse dependency order and does not remove named volumes.

## First-time setup

```bash
cp .env.example .env
# Review .env. Change the local-only development passwords/tokens before sharing this machine.
```

The platform binds to loopback by default:

| Component | Host address |
|---|---|
| Incident Platform API + Incident Room | `http://127.0.0.1:18000/ui/` |
| Platform PostgreSQL | `127.0.0.1:5434` |
| Platform Redis | `127.0.0.1:6380` |
| Nimbus Store API Gateway | `http://127.0.0.1:8080` |
| Nimbus Store frontend | `http://127.0.0.1:3000` |
| TaskFlow API Gateway | `http://127.0.0.1:8010` |
| TaskFlow frontend | `http://127.0.0.1:3010` |

Nimbus Store and TaskFlow retain their own isolated PostgreSQL/Redis instances. The Incident Platform's database and Redis are separate; no demo app database is silently reused for platform state.

## Commands

```bash
make stack-up       # build and start all three projects in dependency order
make stack-status   # inspect each Compose project's containers
make stack-down     # stop in reverse order; keep database volumes
```

To remove local demo data intentionally, remove the named volumes only after the stacks have been stopped. `stack-down` never uses `-v` and is non-destructive to persisted state.

## Controlled HTTP fault injection

Fault injection remains disabled by default. To enable it for a local isolated demo, set `II_HTTP_FAULTS_ENABLED=1` and a random `II_HTTP_FAULT_TOKEN` (at least 24 characters) in `.env`, then recreate the app stacks with `make stack-up`. Never enable this on a shared or production environment.

## Validation boundary

`tests/integration/test_compose_deployment.py` validates the three Compose manifests, network contract, start/stop order, loopback bindings, migration startup command, and safe fault-injection defaults without requiring a Docker daemon.

This stage does not claim a successful Docker build or live Compose startup. Those require Docker Desktop/Engine on the target machine. `make stack-status` reports actual runtime state after startup.
