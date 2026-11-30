"""Realtime fan-out (Stage 11). PostgreSQL stays the single source of truth:
  * a command commits its events to incident_events FIRST;
  * only AFTER the commit does the API publish a tiny wake-up ("incident X has events") on Redis Pub/Sub;
  * every WebSocket connection then reads the ordered events it has not yet sent FROM POSTGRES (cursor = last sequence sent).
Redis therefore carries no data: if it is down, nothing is lost - connections fall back to a short DB poll and catch up from their cursor."""
from .bus import Bus, bus_from_env
from .hub import Hub

__all__ = ["Bus", "Hub", "bus_from_env"]
