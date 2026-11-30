# Stage 34 — Isolated, configurable host ports

## Why

The previous deployment used common host ports including 8000, 8001, 5432 and 5433. Those ports often belong to local development APIs or PostgreSQL instances. Stage 34 moves all published Docker ports to a dedicated range and binds them to loopback by default.

## Default host ports

| Component | Host port | Container port |
|---|---:|---:|
| Incident Platform API / Incident Room | 18000 | 8000 |
| Platform PostgreSQL | 15434 | 5432 |
| Platform Redis | 16380 | 6379 |
| Nimbus PostgreSQL | 15432 | 5432 |
| Nimbus Product | 14001 | 4001 |
| Nimbus Order | 14002 | 4002 |
| Nimbus API Gateway | 18080 | 8080 |
| Nimbus frontend | 13000 | 3000 |
| TaskFlow PostgreSQL | 15433 | 5432 |
| TaskFlow Redis | 16381 | 6379 |
| TaskFlow Auth | 18001 | 8001 |
| TaskFlow Task | 18002 | 8002 |
| TaskFlow Notification | 18003 | 8003 |
| TaskFlow API Gateway | 18010 | 8000 |
| TaskFlow frontend | 13010 | 3000 |

The ports inside Docker networks are unchanged. Service-to-service URLs continue using container DNS and container ports.

## Configure or change ports

Copy `.env.example` to `.env`. Change any published port using the corresponding variable, for example `II_API_PORT`, `TASKFLOW_AUTH_PORT`, or `NIMBUS_POSTGRES_PORT`. `II_BIND_ADDRESS` defaults to `127.0.0.1`; keep it loopback-only for local development.

Before first startup, run:

```bash
make port-check
```

The check validates port ranges, duplicate assignments and whether each configured loopback TCP port can currently be bound. If a port is occupied, edit that variable in `.env` and rerun the check.

Then start the projects with `make stack-up`. All local verification tools read the same `.env` port settings, including `make live-stack-check`, `make fault-campaign`, and `make verify-recovery INCIDENT_ID=...`.

## Limitations

The preflight checks current WSL/Linux loopback bind availability. Docker Desktop on Windows can have additional port reservations that are not visible inside WSL; Docker may still report a bind error. If so, change the corresponding `.env` port and rerun `make stack-up`.
