"""Redis Pub/Sub wake-up bus. Publishing NEVER raises into a request: a Redis outage must not fail (or roll back) a durable incident change."""
from __future__ import annotations
import asyncio, logging, os, time

log = logging.getLogger("ii_platform.realtime")
PREFIX = "ii:incident:"
FEED = "ii:feed"


class Bus:
    def __init__(self, url: str | None):
        self.url, self.publish_failures, self.published, self.connected, self.last_error = url, 0, 0, False, None
        self._client = None
        self._down_until = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    def _sync(self):
        import redis
        if self._client is None:
            self._client = redis.Redis.from_url(self.url, socket_connect_timeout=0.3, socket_timeout=0.3, retry_on_timeout=False)
        return self._client

    def publish(self, incident_ids) -> None:
        """Called AFTER the database transaction committed. Fire-and-forget; after a failure further publishes are skipped for 1 s (circuit breaker)."""
        if not self.enabled or not incident_ids:
            return
        if time.monotonic() < self._down_until:
            self.publish_failures += 1
            return
        try:
            c = self._sync()
            for iid in incident_ids:
                c.publish(PREFIX + str(iid), "1")
            c.publish(FEED, "1")
            self.published += len(incident_ids)
        except Exception as e:                                           # noqa: BLE001
            self.publish_failures += 1; self.last_error = type(e).__name__; self._down_until = time.monotonic() + 1.0
            self._client = None
            log.warning("realtime publish failed (%s); clients fall back to DB polling", type(e).__name__)

    async def subscribe_forever(self, hub) -> None:
        """Background task: wake the hub on every message; reconnect with capped backoff. Cancelled on shutdown."""
        if not self.enabled:
            return
        import redis.asyncio as aioredis
        delay = 0.2
        while True:
            client = None
            try:
                client = aioredis.Redis.from_url(self.url, socket_connect_timeout=1, health_check_interval=5)
                ps = client.pubsub(ignore_subscribe_messages=True)
                await ps.psubscribe(PREFIX + "*", FEED)
                self.connected, delay = True, 0.2
                hub.redis_reconnected()                                   # anything published while we were blind is picked up from the DB
                async for m in ps.listen():
                    ch = m["channel"].decode() if isinstance(m["channel"], bytes) else m["channel"]
                    hub.notify(ch[len(PREFIX):] if ch.startswith(PREFIX) else None)
            except asyncio.CancelledError:
                raise
            except Exception as e:                                       # noqa: BLE001
                self.last_error = type(e).__name__
            finally:
                self.connected = False
                if client is not None:
                    try: await client.aclose()
                    except Exception: pass                               # noqa: BLE001
            await asyncio.sleep(delay); delay = min(delay * 2, 2.0)


def bus_from_env() -> Bus:
    return Bus(os.environ.get("REDIS_URL") or None)
