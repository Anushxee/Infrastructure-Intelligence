# Actions, runbooks and safety (Stage 13)

**What this is:** the only way anything on the system can be changed from the Incident Room. It is deliberately small and boring.

## Request -> approve -> execute
```
responder: POST /api/incidents/{id}/actions {action_type, parameters, reason}   (Idempotency-Key required)
   |  validate against shared/constants/actions.json (type, schema, bounds, target allowlist)  -> 400 if not
   v
low risk (read-only)  -> APPROVED by policy:low-risk-auto
medium / high         -> PENDING_APPROVAL -> a DIFFERENT admin: POST /api/actions/{id}/approve   (or /reject with a reason)
   v
responder/admin: POST /api/actions/{id}/execute      (no body)
   claim EXECUTING (committed) -> run fixed argv, shell=False, timeout -> SUCCEEDED | FAILED  (event + audit, one transaction)
unapproved / unexecuted past expires_at -> EXPIRED, can never run
```
Executing never changes the incident status. A result is **not recovery**: recovery needs objective evidence (Stage 15).

## Catalog
| action | risk | approval | timeout | reversible |
|---|---|---|---|---|
| RUN_HEALTH_CHECK | low (read-only) | auto by policy | 10 s | n/a |
| RESTART_SERVICE | medium | different admin | 45 s | no |
| RESTART_DATABASE | high | different admin | 60 s | no |
| FLUSH_CACHE | high | different admin | 20 s | no |

`GET /api/actions/catalog` returns the live catalog (risk, targets, TTL, reversibility, parameter schema) and the execution mode.

## Execution mode
`II_ACTIONS_MODE=dry_run` (default): mutating actions record the exact command that WOULD run and change nothing. `live`: they run
(`docker restart -t N <container>`, `docker exec ii-redis redis-cli FLUSHALL`). Health checks are read-only and always real.

## What cannot happen (each is a test)
- a request carrying a command/shell field (422, nothing stored); any route that executes arbitrary commands
- an action outside the allowlist, with out-of-bounds parameters, or against a non-allowlisted target
- self-approval of a medium/high action (service check and database CHECK)
- viewer / service (AI, pipeline) requesting, approving or executing
- running an expired action; running twice under concurrency; running on a RESOLVED / FALSE_POSITIVE incident
- an action state without its durable event (database trigger), editing a request or a finished action (database trigger)

## Runbooks
`GET /api/incidents/{id}/runbook` matches guidance from the incident's stored suspect + anomalous metrics via the declared service
kinds in `shared/constants/runbooks.json`. Steps are `investigate` / `mitigate` / `verify`; a mitigation step may suggest an action,
shown valid or invalid with the reason; "Prefill request" only fills the form.

## Known limits
Live mode untested against real Docker here; risk levels/TTLs are the engineer's judgement; no per-user rate limit yet (Stage 22).
