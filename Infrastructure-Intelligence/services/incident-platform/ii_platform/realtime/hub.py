"""In-process registry of WebSocket waiters. notify() only WAKES them; data always comes from PostgreSQL."""
from __future__ import annotations
import asyncio


class Hub:
    def __init__(self, max_clients: int = 200):
        self.max_clients = max_clients
        self._waiters: dict[str | None, set[asyncio.Event]] = {}
        self.clients = 0
        self.wakeups = 0

    def register(self, key: str | None) -> asyncio.Event | None:
        if self.clients >= self.max_clients:
            return None
        ev = asyncio.Event(); self._waiters.setdefault(key, set()).add(ev); self.clients += 1
        return ev

    def unregister(self, key: str | None, ev: asyncio.Event) -> None:
        s = self._waiters.get(key)
        if s and ev in s:
            s.discard(ev); self.clients -= 1
            if not s: self._waiters.pop(key, None)

    def notify(self, incident_id: str | None) -> None:
        self.wakeups += 1
        for key in (incident_id, None):                                  # None = feed subscribers (every change)
            for ev in list(self._waiters.get(key, ())):
                ev.set()

    def redis_reconnected(self) -> None:
        for s in list(self._waiters.values()):
            for ev in list(s): ev.set()
