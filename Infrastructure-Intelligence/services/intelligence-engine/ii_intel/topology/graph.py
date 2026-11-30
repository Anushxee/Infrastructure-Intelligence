"""Stateful topology graph with an explicit EDGE LIFECYCLE (fixes MVP finding F-3).

Problem: discovery samples TCP tables briefly, so a perfectly healthy but idle system can yield a
snapshot with ALL nodes and ZERO edges. Treating "edge absent from snapshot" as "edge removed" produces
false topology-change events.

Rule implemented here - absence of an edge is only REMOVAL evidence when an endpoint service is gone:

    edge in snapshot                                 -> ACTIVE
    edge missing, an endpoint service absent         -> BROKEN      (hard evidence, reason names the endpoint)
    edge missing, endpoints up, age <= TTL           -> UNOBSERVED  (idle/unsampled; informational only)
    edge missing, endpoints up, age  > TTL           -> EXPIRED     (our knowledge is STALE; flagged, not a removal)
    BROKEN edge whose endpoints returned             -> UNOBSERVED  (recovery NOT confirmed until edge is seen again)
"""
from __future__ import annotations
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .models import EdgeStatus, TopologySnapshot
from .normalizer import load_constants


class OutOfOrderSnapshot(ValueError):
    pass


def _dt(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


@dataclass
class TrackedService:
    service_id: str
    present: bool
    first_seen_at: str
    last_seen_at: str


@dataclass
class TrackedEdge:
    edge_id: str
    source: str
    target: str
    remote_port: int
    status: EdgeStatus
    reason: str
    first_seen_at: str
    last_seen_at: str
    last_observed_connections: int


@dataclass(frozen=True)
class GraphEvent:
    kind: str            # SERVICE_APPEARED|SERVICE_DISAPPEARED|SERVICE_RETURNED|EDGE_DISCOVERED|EDGE_BROKEN|EDGE_RESTORED|EDGE_UNOBSERVED|EDGE_EXPIRED
    subject: str         # service_id or edge_id
    status_from: str | None
    status_to: str
    reason: str
    at: str

    @property
    def is_topology_change(self) -> bool:
        """True only for evidence-backed changes. UNOBSERVED / EXPIRED are staleness signals, never changes."""
        return self.kind in {"SERVICE_APPEARED", "SERVICE_DISAPPEARED", "SERVICE_RETURNED",
                             "EDGE_DISCOVERED", "EDGE_BROKEN", "EDGE_RESTORED"}


@dataclass
class GraphUpdate:
    snapshot_id: str
    captured_at: str
    initial: bool = False
    duplicate: bool = False
    events: list[GraphEvent] = field(default_factory=list)

    @property
    def changes(self) -> list[GraphEvent]:
        return [e for e in self.events if e.is_topology_change]

    @property
    def staleness(self) -> list[GraphEvent]:
        return [e for e in self.events if e.kind in {"EDGE_EXPIRED"}]


class TopologyGraph:
    def __init__(self, edge_ttl_seconds: int | None = None):
        self.edge_ttl_seconds = edge_ttl_seconds if edge_ttl_seconds is not None else load_constants()["edge_ttl_seconds"]
        self.services: dict[str, TrackedService] = {}
        self.edges: dict[str, TrackedEdge] = {}
        self.as_of: str | None = None
        self.last_snapshot_id: str | None = None
        self._applied: set[str] = set()

    # ------------------------------------------------------------------------------------------
    def update(self, snap: TopologySnapshot) -> GraphUpdate:
        if snap.snapshot_id in self._applied:
            return GraphUpdate(snap.snapshot_id, snap.captured_at, duplicate=True)
        if self.as_of is not None and _dt(snap.captured_at) < _dt(self.as_of):
            raise OutOfOrderSnapshot(f"snapshot {snap.captured_at} is older than graph state {self.as_of}")

        t, up = snap.captured_at, GraphUpdate(snap.snapshot_id, snap.captured_at, initial=self.as_of is None)
        present = snap.service_ids()

        # services
        for sid in sorted(present):
            ts = self.services.get(sid)
            if ts is None:
                self.services[sid] = TrackedService(sid, True, t, t)
                up.events.append(GraphEvent("SERVICE_APPEARED", sid, None, "present", "first observation", t))
            else:
                if not ts.present:
                    up.events.append(GraphEvent("SERVICE_RETURNED", sid, "absent", "present", "service observed again", t))
                ts.present, ts.last_seen_at = True, t
        for sid, ts in sorted(self.services.items()):
            if sid not in present and ts.present:
                ts.present = False
                up.events.append(GraphEvent("SERVICE_DISAPPEARED", sid, "present", "absent", "service missing from snapshot", t))

        # edges seen now
        seen = {e.edge_id: e for e in snap.edges}
        for eid, e in sorted(seen.items()):
            te = self.edges.get(eid)
            if te is None:
                self.edges[eid] = TrackedEdge(eid, e.source, e.target, e.remote_port, EdgeStatus.ACTIVE, "observed", t, t, e.observed_connections)
                up.events.append(GraphEvent("EDGE_DISCOVERED", eid, None, "ACTIVE", "first observation", t))
                continue
            prev = te.status
            te.status, te.reason, te.last_seen_at, te.last_observed_connections = EdgeStatus.ACTIVE, "observed", t, e.observed_connections
            if prev is not EdgeStatus.ACTIVE:
                up.events.append(GraphEvent("EDGE_RESTORED", eid, prev.value, "ACTIVE", f"edge observed again (was {prev.value})", t))

        # known edges not seen now
        for eid, te in sorted(self.edges.items()):
            if eid in seen:
                continue
            missing = [s for s in (te.source, te.target) if s not in present]
            prev = te.status
            if missing:
                new, reason = EdgeStatus.BROKEN, "endpoint_missing:" + ",".join(missing)
            else:
                age = (_dt(t) - _dt(te.last_seen_at)).total_seconds()
                if age > self.edge_ttl_seconds:
                    new, reason = EdgeStatus.EXPIRED, f"not_observed_for_{int(age)}s_exceeds_ttl_{self.edge_ttl_seconds}s"
                elif prev is EdgeStatus.BROKEN:
                    new, reason = EdgeStatus.UNOBSERVED, "endpoints_returned_edge_not_yet_observed"
                else:
                    new, reason = EdgeStatus.UNOBSERVED, "endpoints_up_edge_not_sampled"
            te.status, te.reason = new, reason
            if new is prev:
                continue
            kind = {EdgeStatus.BROKEN: "EDGE_BROKEN", EdgeStatus.UNOBSERVED: "EDGE_UNOBSERVED", EdgeStatus.EXPIRED: "EDGE_EXPIRED"}[new]
            up.events.append(GraphEvent(kind, eid, prev.value, new.value, reason, t))

        self.as_of, self.last_snapshot_id = t, snap.snapshot_id
        self._applied.add(snap.snapshot_id)
        return up

    # ------------------------------------------------------------------------------------------
    def is_stale(self, now: str, max_age_seconds: int | None = None) -> bool:
        """True if the graph hasn't been refreshed recently (consumers must flag stale topology)."""
        if self.as_of is None:
            return True
        return (_dt(now) - _dt(self.as_of)).total_seconds() > (max_age_seconds if max_age_seconds is not None else self.edge_ttl_seconds)

    def to_dict(self) -> dict:
        return {"schema_version": 1, "as_of": self.as_of, "last_snapshot_id": self.last_snapshot_id,
                "services": [vars(s).copy() for _, s in sorted(self.services.items())],
                "edges": [{**vars(e), "status": e.status.value} for _, e in sorted(self.edges.items())]}

    @classmethod
    def from_dict(cls, d: dict, edge_ttl_seconds: int | None = None) -> "TopologyGraph":
        g = cls(edge_ttl_seconds)
        g.as_of, g.last_snapshot_id = d["as_of"], d["last_snapshot_id"]
        g.services = {s["service_id"]: TrackedService(**s) for s in d["services"]}
        g.edges = {e["edge_id"]: TrackedEdge(**{**e, "status": EdgeStatus(e["status"])}) for e in d["edges"]}
        if g.last_snapshot_id:
            g._applied.add(g.last_snapshot_id)
        return g

    def save(self, path) -> None:
        p = Path(path); p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp"); tmp.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8"); tmp.replace(p)

    @classmethod
    def load(cls, path, edge_ttl_seconds: int | None = None) -> "TopologyGraph":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")), edge_ttl_seconds)
