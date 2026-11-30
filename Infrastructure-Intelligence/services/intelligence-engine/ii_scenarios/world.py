"""The scenario world: Nimbus's real services + labelled simulated extension services, their dependency edges and healthy baselines."""
from __future__ import annotations
import json
from collections import deque
from functools import lru_cache

from ii_intel.topology.models import Service, TopologyEdge, TopologyNode, TopologySnapshot, make_edge_id
from .paths import scenarios_dir

EDGE_METRICS = ("network_latency_ms", "packet_loss_ratio", "connection_resets_per_min", "connection_timeouts_per_min", "dns_failure_rate")


@lru_cache(maxsize=None)
def _load(path: str) -> dict:
    return json.loads(open(path, encoding="utf-8").read())


class World:
    def __init__(self, data: dict | None = None):
        self.d = data or _load(str(scenarios_dir() / "world.json"))
        self.services: dict = self.d["services"]
        self.edges = [tuple(e) for e in self.d["edges"]]
        self.tick_s: int = self.d["tick_seconds"]
        self.baseline_ticks: int = self.d["baseline_ticks"]
        self._out: dict[str, list[str]] = {}
        self._in: dict[str, list[str]] = {}
        for s, t, _ in self.edges:
            self._out.setdefault(s, []).append(t)          # s depends on t
            self._in.setdefault(t, []).append(s)           # t has dependent s
        for s in self.services:
            self._out.setdefault(s, []); self._in.setdefault(s, [])
        for s, t, _ in self.edges:
            assert s in self.services and t in self.services, f"edge references an unknown service: {s}->{t}"

    def kind(self, sid: str) -> str:
        return self.services[sid]["kind"]

    def is_simulated(self, sid: str) -> bool:
        return bool(self.services[sid].get("simulated"))

    def has_edge(self, source: str, target: str) -> bool:
        return target in self._out.get(source, [])

    def reach(self, start: str, direction: str, max_hops: int) -> dict[str, int]:
        """BFS hop distance. 'dependents' = services that (transitively) depend on start; 'dependencies' = what start depends on."""
        adj = self._in if direction == "dependents" else self._out
        seen, q = {start: 0}, deque([start])
        while q:
            n = q.popleft()
            if seen[n] >= max_hops:
                continue
            for m in adj.get(n, []):
                if m not in seen:
                    seen[m] = seen[n] + 1; q.append(m)
        seen.pop(start)
        return seen

    def baseline(self, sid: str, metric: str, edge: bool = False) -> tuple[float, float] | None:
        b = self.d["baselines"]
        if edge:
            v = b["edge"].get(metric)
        else:
            v = self.services[sid].get("metrics", {}).get(metric) or b.get(self.kind(sid), {}).get(metric) or b["all"].get(metric)
        return tuple(v) if v else None

    def core_metrics(self, sid: str) -> list[str]:
        c = self.d["core"]
        return list(dict.fromkeys(c["all"] + c.get(self.kind(sid), [])))

    def snapshot(self, captured_at: str) -> TopologySnapshot:
        """The world as a normalized topology snapshot. Provenance is declared in the node image tag: real services 'nimbus', others 'simulated'."""
        nodes, services, edges = [], [], []
        for sid, s in self.services.items():
            deps = tuple(sorted(self._out[sid]))
            nodes.append(TopologyNode(id=f"container:{sid}", service_id=sid, type=s["kind"], name=sid, image="simulated" if s.get("simulated") else "nimbus",
                                      state="running", networks=(), docker_exposed_ports=(), observed_listening_ports=(), identified_via="scenario-world"))
            services.append(Service(service_id=sid, name=sid, type=s["kind"], environment="local", host="localhost", port=None, status="unknown",
                                    labels={"simulated": str(bool(s.get("simulated"))).lower()}, dependencies=deps))
        for s, t, port in self.edges:
            edges.append(TopologyEdge(edge_id=make_edge_id(s, t, port), source=s, target=t, protocol="tcp", remote_port=port, state="ESTABLISHED",
                                      observed_connections=2, observed_at=captured_at, evidence="scenario-world declared edge"))
        return TopologySnapshot(snapshot_id=f"world-{captured_at}", captured_at=captured_at, discovery_method="scenario-world", docker_enrichment_active=False,
                                nodes=tuple(nodes), edges=tuple(edges), services=tuple(services))
