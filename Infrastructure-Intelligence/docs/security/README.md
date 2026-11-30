# Security controls (Stage 22)

Scope: a controlled local reliability lab, not production auth. Bearer tokens remain the identity mechanism (no OIDC, no token expiry); Stage 22 adds abuse limits, signed machine-to-machine
requests and security observability on top. Nothing here makes the platform internet-ready; see "Not covered".

## Who calls the API, and what protects them
| Caller | Identity | Controls |
|---|---|---|
| Browser (Incident Room) | bearer token, role viewer/responder/admin | per-actor rate limit, failed-auth lockout, size/depth limits, server-side RBAC. **Never signs**: a browser cannot keep a long-lived secret. |
| Intelligence producers / scripts (`service`) | bearer token **plus** HMAC request signing | everything above + signature, timestamp tolerance, one-time nonce (replay protection) |
| Operators using scripts (`admin` with keys) | same as service | same |
| WebSocket clients | token in the first message (never the URL) | lockout, per-actor connection budget (`ws`), message size cap, message-rate cap |

## Rate limiting
Fixed 60 s windows, counted **per authenticated actor** (two users never share a budget; one actor's several tokens share one) in PostgreSQL table `rate_counters` (atomic upsert), so the limit
is shared by all workers and **survives an API restart**. Buckets (defaults): `read` 600, `write` 120, `ingest` (`POST /api/events`) 1200, `heavy` 30 (scenario runs/recovery, investigator, replay,
postmortem, handoff, similarity, evaluations), `ws` 300 connections, `authfail` 20 failed authentications. Over the limit: `429 RATE_LIMITED` with `Retry-After` and `X-RateLimit-Limit/Remaining/Reset`
on every authenticated response. `/health` and `/ui` are not limited.
* Failed authentication is counted per **client address** and, once the budget is spent, that address is refused outright for the rest of the window - even with a valid token (otherwise a correct guess would pass).
  Trade-off: users behind one NAT share that lockout. `X-Forwarded-For` is ignored unless `trust_forwarded_for` is set (only behind a proxy you control), so it cannot be used to dodge the lockout.
* Fixed windows allow up to 2x the limit across a window boundary. A token bucket would not; this was chosen because the counter is one atomic SQL statement.
* The first rejection per window is audited (`RATE_LIMITED`); later rejections are not, so an attacker cannot flood the audit log.

## Request signing (service-to-service)
Enabled per principal by giving its token entry `signing_keys` (1-3 keys, secrets >= 32 chars). A principal with keys must sign **every** request. Canonical string
`II-HMAC-SHA256-V1 \n METHOD \n PATH \n CANONICAL_QUERY \n TIMESTAMP \n NONCE \n SHA256(BODY)`, headers `X-II-Key-Id`, `X-II-Timestamp`, `X-II-Nonce`, `X-II-Signature` (hex HMAC-SHA256).
Client helper: `ii_platform.security.signing.sign_request(...)`; `scripts/demo/seed_incident_room.py` signs when `II_SIGNING_KEY_ID` and `II_SIGNING_KEY` are set. The format is frozen by a test vector.
* **Timestamp** within +/-300 s of the server clock, else `SIGNATURE_STALE`. Keep client clocks in sync (NTP).
* **Replay protection**: each `(actor, nonce)` is accepted once (PostgreSQL primary key - concurrent replays: exactly one wins; survives restarts). The nonce is consumed only after the signature verified, so a forged request cannot burn a real caller's nonces. A retry after a timeout must use a **new nonce** (and the same `Idempotency-Key`, which makes the retry safe).
* **Rotation**: add the new key beside the old one, move callers over, delete the old key and restart. Unknown or removed key ids are `SIGNATURE_INVALID` and cost the same work as a wrong signature.
* **Policy**: `II_REQUIRE_SIGNED_ROLES=service` makes the API refuse to start if any principal of that role has no key. Default is empty (unsigned service calls allowed) so the local demo works without key management - set it on any shared host.
* Not signed: browsers, WebSocket (bearer token only).

## Size and shape limits
Body cap 1 MiB (`II_MAX_BODY_BYTES`): refused by `Content-Length` before reading, and while streaming for chunked bodies (`413 REQUEST_TOO_LARGE`). JSON nested deeper than 32 levels is `400` (a bracket bomb would otherwise exhaust the parser).
WebSocket messages: 64 KiB max (close 1009), 50 messages per 10 s (close 4429). Existing field limits (title 200, comment 4000, list lengths, pagination `limit <= 1000`) are unchanged.

## Secrets
Keys live only in `II_API_TOKENS` (environment / secret store), never in the repo (a test scans tracked files; `.env.example` holds placeholders). `Principal.__repr__` hides keys; configuration errors never echo a secret; audit rows, logs and the security feed never contain tokens, keys, signatures or bodies (a test greps for them).

## Observability
Every security event is one audit row and one structured log line: `RATE_LIMITED`, `AUTH_LOCKOUT`, `SIGNATURE_REQUIRED|INVALID|STALE`, `REPLAY_REJECTED`, `AUTHZ_DENIED`. Source addresses are stored as a 12-hex hash tag, not raw. Admins read them at `GET /api/security/events?action=&limit=`.

## Not covered (honest limits)
No TLS termination (put a proxy in front), no token expiry or revocation list (removing a token requires a restart), no per-IP limit for authenticated traffic, no distributed attack protection, no request signing for browsers, no response signing. Fixed-window counters are not exact across window edges. Counter and nonce tables grow until the 1% opportunistic purge and the startup purge run.
