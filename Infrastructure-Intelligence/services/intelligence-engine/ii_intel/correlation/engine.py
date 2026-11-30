"""Incremental, explainable correlator.

LINK RULES (a link needs |dt| <= window AND at least one of):
  shared_evidence       the two symptoms rest on the same underlying metric observation
  same_service          they are about the same service
  direct_dependency     one service depends on the other (topology edge)
  transitive_dependency a -> m -> b  (a depends on m, m depends on b)
  common_dependency     a -> m <- b  (both depend on m; m need not be abnormal itself)
  scenario_context      both belong to the same controlled experiment (weak, optional)
NOT linked: a <- m -> b (common DEPENDENTS): two independent upstreams do not cause each other's symptoms.
strength = base[kind] * temporal_factor * edge_status_factor ; group confidence = weakest link of the strongest spanning tree.
Missing topology => no topology links, flagged. Stale topology => confidence reduced, flagged.
"""
from __future__ import annotations
import uuid
from datetime import timedelta
from itertools import product

from ..topology.graph import TopologyGraph
from .models import CORR_NS, CorrelationUpdate, Group, Link, Symptom, from_anomaly, from_graph_event, iso, load_config

KIND_ORDER = ["shared_evidence", "same_service", "direct_dependency", "transitive_dependency", "common_dependency", "scenario_context"]
TOPOLOGY_KINDS = {"direct_dependency", "transitive_dependency", "common_dependency"}


class Correlator:
    def __init__(self, topology: TopologyGraph | None = None, config: dict | None = None):
        self.cfg = config or load_config()
        if self.cfg["max_hops"] > 2:
            raise ValueError("max_hops > 2 is not supported (direct, transitive chain, common dependency only)")
        self.topology = topology
        self._groups: dict[str, Group] = {}
        self._group_of: dict[str, str] = {}
        self._symptoms: dict[str, Symptom] = {}
        self._seq = 0

    # ------------------------------------------------------------------ public API
    def set_topology(self, topology: TopologyGraph | None) -> None:
        self.topology = topology

    def add_anomaly(self, payload: dict, scenario_run_id: str | None = None) -> CorrelationUpdate:
        return self.add(from_anomaly(payload, scenario_run_id))

    def add_topology_changes(self, events) -> list[CorrelationUpdate]:
        return [self.add(s) for s in (from_graph_event(e) for e in events) if s is not None]

    def add(self, s: Symptom) -> CorrelationUpdate:
        if s.symptom_id in self._symptoms:
            gid = self._group_of[s.symptom_id]
            return CorrelationUpdate(gid, s.symptom_id, False, True, [], self.result(gid))
        links = [l for other in self._symptoms.values() if (l := self.pair_link(s, other)) is not None]
        touched = sorted({self._group_of[l.b if l.a == s.symptom_id else l.a] for l in links}, key=lambda g: self._groups[g].seq)
        merged: list[str] = []
        if not touched:
            self._seq += 1
            gid = str(uuid.uuid5(CORR_NS, f"candidate|{s.symptom_id}"))
            self._groups[gid] = Group(gid, self._seq)
            new = True
        else:
            gid, new = touched[0], False                      # the OLDEST candidate wins any merge (stable ids for the platform)
            for loser in touched[1:]:
                lg = self._groups.pop(loser)
                g = self._groups[gid]
                g.symptoms.update(lg.symptoms); g.links.update(lg.links); g.merged_candidates += [loser, *lg.merged_candidates]
                for sid in lg.symptoms:
                    self._group_of[sid] = gid
                merged.append(loser)
        g = self._groups[gid]
        g.symptoms[s.symptom_id] = s
        self._symptoms[s.symptom_id] = s
        self._group_of[s.symptom_id] = gid
        for l in links:
            g.links[l.key()] = l
        return CorrelationUpdate(gid, s.symptom_id, new, False, merged, self.result(gid))

    def candidate_ids(self) -> list[str]:
        return sorted(self._groups, key=lambda g: self._groups[g].seq)

    def partition(self) -> set[frozenset[str]]:
        return {frozenset(g.symptoms) for g in self._groups.values()}

    # ------------------------------------------------------------------ linking
    def _tf(self, a: Symptom, b: Symptom) -> float | None:
        dt = abs((a.at - b.at).total_seconds())
        w = self.cfg["window_s"]
        return None if dt > w else 1 - (1 - self.cfg["temporal_floor"]) * (dt / w)

    def pair_link(self, a: Symptom, b: Symptom) -> Link | None:
        tf = self._tf(a, b)
        if tf is None:
            return None
        base, cands = self.cfg["base_strength"], []
        shared = sorted(set(a.evidence_refs) & set(b.evidence_refs))
        if shared:
            cands.append(Link(a.symptom_id, b.symptom_id, "shared_evidence", round(base["shared_evidence"] * tf, 4), tuple(shared)))
        if set(a.services) & set(b.services):
            cands.append(Link(a.symptom_id, b.symptom_id, "same_service", round(base["same_service"] * tf, 4), (a.symptom_id, b.symptom_id)))
        if self.topology is not None:
            best = None
            for sa, sb in product(a.services, b.services):
                if sa != sb and (p := self._dependency_path(sa, sb)) is not None:
                    kind, edges, via = p
                    factor = min(self.cfg["edge_status_factor"][self.topology.edges[e].status.value] for e in edges)
                    cand = Link(a.symptom_id, b.symptom_id, kind, round(base[kind] * tf * factor, 4), tuple(edges), tuple(edges), tuple(via))
                    if best is None or (cand.strength, -KIND_ORDER.index(kind)) > (best.strength, -KIND_ORDER.index(best.kind)):
                        best = cand
            if best:
                cands.append(best)
        if a.scenario_run_id and a.scenario_run_id == b.scenario_run_id:
            cands.append(Link(a.symptom_id, b.symptom_id, "scenario_context", round(base["scenario_context"] * tf, 4), (a.scenario_run_id,)))
        if not cands:
            return None
        best = max(cands, key=lambda l: (l.strength, -KIND_ORDER.index(l.kind)))
        lo, hi = sorted((a.symptom_id, b.symptom_id))             # links are symmetric: canonical order, so payloads never depend on arrival order
        return Link(lo, hi, best.kind, best.strength, best.evidence_refs, best.edges, best.via)

    def _dependency_path(self, a: str, b: str):
        """(kind, [edge_ids], [via services]) or None. source DEPENDS ON target."""
        edges = self.topology.edges
        out: dict[str, list] = {}
        for e in edges.values():
            out.setdefault(e.source, []).append(e)
        direct = lambda x, y: sorted(e.edge_id for e in out.get(x, []) if e.target == y)
        for x, y in ((a, b), (b, a)):                                       # 1 hop
            if direct(x, y):
                return "direct_dependency", [direct(x, y)[0]], []
        if self.cfg["max_hops"] < 2:
            return None
        for x, y in ((a, b), (b, a)):                                       # a -> m -> b
            for m in sorted({e.target for e in out.get(x, [])}):
                if m not in (a, b) and direct(m, y):
                    return "transitive_dependency", [direct(x, m)[0], direct(m, y)[0]], [m]
        for m in sorted({e.target for e in out.get(a, [])} & {e.target for e in out.get(b, [])}):   # a -> m <- b
            if m not in (a, b):
                return "common_dependency", [direct(a, m)[0], direct(b, m)[0]], [m]
        return None

    # ------------------------------------------------------------------ result
    def result(self, candidate_id: str) -> dict:
        g = self._groups[candidate_id]
        syms = sorted(g.symptoms.values(), key=lambda s: (s.at, s.symptom_id))
        affected = sorted({svc for s in syms for svc in s.services})
        links = sorted(g.links.values(), key=lambda l: (l.a, l.b))
        related = sorted({v for l in links for v in l.via} - set(affected))
        seen_edges: dict[str, Link] = {}
        for l in links:
            for e in l.edges:
                if e not in seen_edges or l.strength > seen_edges[e].strength:
                    seen_edges[e] = l
        reasons = {eid: f"{l.kind}; edge {self.topology.edges[eid].status.value}" for eid, l in seen_edges.items()}
        if self.topology is not None:                              # an edge a topology-change symptom is ABOUT is itself observed evidence
            for s in syms:
                if s.kind == "topology_change" and s.topology_ref in self.topology.edges:
                    reasons[s.topology_ref] = f"topology_change; edge {self.topology.edges[s.topology_ref].status.value}"
        evidence_edges = []
        for eid in sorted(reasons):
            te = self.topology.edges[eid]
            evidence_edges.append({"source": te.source, "target": te.target, "reason": reasons[eid], "edge_id": eid, "evidence_ref": eid})
        window_end = syms[-1].at
        known = set(self.topology.services) if self.topology is not None else set()
        available = self.topology is not None and bool(known) and set(affected) <= known
        stale = self.topology is not None and (self.topology.is_stale(iso(window_end), None) or any(self.topology.edges[e].status.value == "EXPIRED" for e in reasons))
        conf = self._bottleneck(g, syms) * (self.cfg["stale_topology_factor"] if stale and reasons else 1.0)
        res = {
            "incident_candidate_id": candidate_id, "affected_services": affected, "related_services": related, "evidence_edges": evidence_edges,
            "alert_count_raw": len(syms), "alert_count_grouped": 1, "confidence": round(conf, 4),
            "anomaly_ids": sorted(s.symptom_id for s in syms if s.kind == "anomaly"), "topology_stale": bool(stale), "topology_available": bool(available),
            "window_start": iso(syms[0].at), "window_end": iso(window_end), "correlation_version": self.cfg["version"],
            "links": [{"from_symptom_id": l.a, "to_symptom_id": l.b, "kind": l.kind, "strength": l.strength, "evidence_refs": list(l.evidence_refs)} for l in links],
        }
        topo = sorted({s.topology_ref for s in syms if s.kind == "topology_change"})
        if topo:
            res["topology_changes"] = topo
        if g.merged_candidates:
            res["merged_candidates"] = sorted(g.merged_candidates)
        return res

    @staticmethod
    def _bottleneck(g: Group, syms) -> float:
        """Weakest link of the strongest spanning tree (Kruskal on max weights). A single symptom makes no grouping claim: 1.0."""
        if len(syms) == 1:
            return 1.0
        parent = {s.symptom_id: s.symptom_id for s in syms}
        find = lambda x: x if parent[x] == x else find(parent[x])
        comps, weakest = len(syms), 1.0
        for l in sorted(g.links.values(), key=lambda l: (-l.strength, l.a, l.b)):
            ra, rb = find(l.a), find(l.b)
            if ra != rb:
                parent[ra] = rb; comps -= 1; weakest = min(weakest, l.strength)
                if comps == 1:
                    break
        return weakest
