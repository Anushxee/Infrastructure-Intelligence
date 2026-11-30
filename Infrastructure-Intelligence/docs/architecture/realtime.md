# Realtime collaboration (Stage 11)

```
command (REST) --> PostgreSQL transaction: incidents.last_sequence++ , INSERT incident_events   (durable, gapless per incident)
                         | COMMIT
                         v
             API publishes a data-free wake-up on Redis  (ii:incident:<id>, ii:feed)   -- failure is swallowed, never rolls anything back
                         v
   every API process: Redis subscriber -> Hub.notify -> wakes that incident's WebSocket loops
                         v
   each WebSocket loop: SELECT events WHERE sequence > cursor ORDER BY sequence  (PostgreSQL)  -> send -> advance cursor
```
* **Persist first, broadcast after commit**: the wake-up is sent from the request dependency teardown, after the transaction block ended; the payload is never trusted - clients only ever receive rows read back from PostgreSQL.
* **Ordering/duplicates**: the cursor only moves forward; sequence is the DB's gapless per-incident counter; a reconnect passes `?after_sequence=<last applied>`.
* **Redis down**: publishes are skipped (1 s circuit breaker), requests are unaffected, connected clients fall back to a DB poll every `II_WS_POLL_SECONDS`, the subscriber reconnects with backoff and re-wakes everyone. `GET /api/meta/realtime` shows `mode: push | db-poll-fallback`.
* **Protocol**: `ws://host/ws/incidents/{id}?after_sequence=N` and `/ws/feed`. First client message `{"type":"auth","token":...}` (5 s), then server `hello`, `event` (same shape as `/timeline` events), `heartbeat`, `pong`. Close codes: 4400 bad id, 4401 unauthenticated, 4403 forbidden, 4404 unknown incident, 4429 connection cap.
* Run Redis (free): `redis-server` or `docker run -p 6379:6379 redis:7`, set `REDIS_URL`.
