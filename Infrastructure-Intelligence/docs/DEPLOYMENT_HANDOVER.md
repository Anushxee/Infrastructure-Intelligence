# Infrastructure Intelligence — Deployment Handover

Last verified: 19 November 2026

## 1. Project location

`~/ii-stage34/infrastructure-intelligence`

## 2. Git checkpoints

- `6257432` — Nimbus database isolation and checkout proxy fixes.
- `999e2d3` — Initial deployment handover documentation.
- `ba80c35` — Completed deployment handover.

## 3. Nimbus Store ports

| Service | Host port |
|---|---:|
| Frontend | 13000 |
| API Gateway | 18080 |
| Product Service | 14001 |
| Order Service | 14002 |
| PostgreSQL | 15432 |

## 4. Infrastructure Intelligence ports

| Service | Host port |
|---|---:|
| API | 18000 |
| PostgreSQL | 15434 |
| Redis | 16380 |

Preserve existing containers, databases and volumes.

## 5. Permanent fixes

### Container-name collision

Nimbus uses unique container names, separate from existing Infrastructure Intelligence containers.

### PostgreSQL networking

Nimbus PostgreSQL has the network alias `nimbus-db`.

Both product-service and order-service use:

`PGHOST=nimbus-db`

Do not revert to the ambiguous hostname `postgres`.

### Persisted PostgreSQL password

The existing Nimbus PostgreSQL role password was corrected in place. Its existing database volume was preserved.

Do not delete or recreate the volume to resolve authentication problems.

### API gateway POST forwarding

Gateway proxy routes must be registered before `express.json()`.

Parsing the request body before proxying caused POST requests to hang and eventually return HTTP 408.

Do not move JSON parsing ahead of the proxy routes.

## 6. Verified checkout

Verified on 19 November 2026:

- Frontend returned HTTP 200.
- Product API returned HTTP 200.
- Orders API returned HTTP 200.
- CORS preflight returned HTTP 204.
- Invalid order POST returned HTTP 400 promptly.
- A real checkout created Order #1.
- The order confirmation page displayed successfully.

## 7. Safe commands

Validate Compose configuration:

```bash
docker compose --env-file .env \
  -f apps/nimbus-store/docker-compose.yml \
  -p nimbus-store config -q
```

Check service status:

```bash
docker compose --env-file .env \
  -f apps/nimbus-store/docker-compose.yml \
  -p nimbus-store ps
```

Run Nimbus regression checks (static contracts plus live, non-destructive health checks):

```bash
make nimbus-check
```

Inspect logs:

```bash
docker compose --env-file .env \
  -f apps/nimbus-store/docker-compose.yml \
  -p nimbus-store logs --tail=100
```

Start/update Nimbus services only when necessary:

```bash
docker compose --env-file .env \
  -f apps/nimbus-store/docker-compose.yml \
  -p nimbus-store up -d --build
```

## 8. Data safety rules

Never use these as routine troubleshooting commands:

- `docker compose down -v`
- `docker volume prune`
- `docker system prune`
- Unverified container deletion
- Database volume deletion or recreation

Never commit `.env`, API tokens or passwords.

## 9. Remaining verification

These are NOT yet established as passed:

- Stock reduction after an order.
- Order persistence after a container restart.
- Invalid-product handling.
- Insufficient-stock handling.
- Live `make nimbus-integration` execution against a disposable isolated stack.

Only mark a check as passed after actually testing it.


## 10. Nimbus integration tests

Run the deeper checkout, stock, persistence and compensation tests with:

```bash
make nimbus-integration
```

This target creates a uniquely named disposable Compose project with its own PostgreSQL volume and dynamically allocated host ports. It does not use the running `nimbus-store` containers or `nimbus-store_pgdata` volume. It tests a successful checkout and exact stock decrement, persistence after PostgreSQL and order-service restarts, unknown-product rejection, insufficient-stock rejection, multi-item stock compensation, and compensation when an order database insert is deliberately rejected by a temporary trigger.

On completion, the script removes only its own uniquely named test project and its project-scoped test volume. Set `NIMBUS_IT_KEEP_STACK=1` to retain that isolated test stack for debugging. The test stack has HTTP fault injection explicitly disabled.

## 10. Disposable integration suite

Run `make nimbus-integration` to build a separate, disposable Nimbus Compose
project for checkout, stock, persistence, invalid-product, insufficient-stock,
compensation, and database-insert-failure checks.

Each run uses a unique Compose project name, unique container names, loopback-only
host ports, and a project-scoped PostgreSQL volume. It does not target the live
`nimbus-store` containers or their `nimbus-store_pgdata` volume. The test stack
is removed after the run. Set `NIMBUS_IT_KEEP_STACK=1` only when intentionally
keeping the isolated test stack for debugging.

The integration suite has not been considered passed until it completes in the
user's WSL/Docker environment. Offline runner safety tests are run before Docker
is invoked.
