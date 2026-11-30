"""Deterministic impact + priority analysis (Stage 9). No ML, no wall clock, no randomness.

Input : EvidenceGraph (Stage 7) + one CORRELATION_RESULT payload [+ optional RCA_RESULT payload].
Output: IMPACT_RESULT payload with a TRANSPARENT priority: every factor, its points, and whether it is OBSERVED or PREDICTED.

  OBSERVED  = rests on evidence that something already happened (anomaly / topology-change evidence); carries evidence_refs.
  PREDICTED = follows from evidenced dependencies or declared paths; carries a `basis`, never evidence_refs, and can never raise priority above LOW alone.
  DECLARED  = the service catalog / SLO file (business metadata discovery cannot know); named as such, and a service missing from it is reported as a limitation.
Response targets (HIGH 10 / MEDIUM 30 / LOW 120 min) are TARGETS, not repair-time predictions.
"""
from __future__ import annotations
import json
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from ii_shared import contracts, impact_rules
from ..evidence import EvidenceGraph, ClaimRejected
from ..evidence.models import Evidence, is_ground_truth

SEVERITY_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}


class ImpactRejected(ValueError):
    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("; ".join(problems))


@lru_cache(maxsize=None)
def _load(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _const(name: str, path=None) -> dict:
    return json.loads(json.dumps(_load(str(path or contracts.shared_dir() / "constants" / name))))


def load_config(path=None) -> dict:
    d = _const("impact.json", path)
    t = d["thresholds"]
    if not (0 < t["medium"] < t["high"]):
        raise ValueError("impact thresholds must satisfy 0 < medium < high")
    if any(v < 0 for grp in d["points"].values() for v in (grp.values() if isinstance(grp, dict) else [grp])):
        raise ValueError("impact points must be non-negative")
    return d


def load_catalog(path=None) -> dict:
    return _const("service_catalog.json", path)


def load_slos(path=None) -> dict:
    return _const("slo.json", path)


@dataclass(frozen=True)
class Factor:
    name: str
    points: int
    kind: str                      # observed | predicted
    reason: str
    evidence_ids: tuple[str, ...] = ()


@dataclass
class ImpactResult:
    payload: dict
    factors: list[Factor]
    total: int
    missing: list[str]
    excluded_evidence_ids: list[str]
    version: str

    def explain(self) -> dict:
        return {"version": self.version, "total_points": self.total, "excluded_evidence_ids": self.excluded_evidence_ids, "missing": self.missing,
                "factors": [{"name": f.name, "points": f.points, "kind": f.kind, "reason": f.reason, "evidence_ids": list(f.evidence_ids)} for f in self.factors]}


def _t(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)


def _crit_rank(catalog: dict, name: str | None) -> int:
    order = catalog["criticality_order"]
    return order.index(name) if name in order else -1


def analyze(graph: EvidenceGraph, correlation: dict, rca: dict | None = None, *, config: dict | None = None, catalog: dict | None = None, slos: dict | None = None) -> ImpactResult:
    cfg, cat, slo = config or load_config(), catalog or load_catalog(), slos or load_slos()
    pts = cfg["points"]
    missing: list[str] = []
    excluded = sorted(e.evidence_id for e in graph.all() if is_ground_truth(e))
    usable = lambda e: e is not None and not is_ground_truth(e)

    # ---- OBSERVED symptoms: service -> evidence (anomalies named by the correlation result + evidenced negative topology changes)
    sympt: dict[str, list[Evidence]] = {}
    for aid in correlation["anomaly_ids"]:
        e = graph.get(aid)
        if e is None or e.evidence_type != "anomaly" or not usable(e):
            missing.append(f"anomaly {aid} named by the correlation result is not in the evidence graph; it is not counted")
            continue
        sympt.setdefault(e.payload["service_id"], []).append(e)
    wanted = set(correlation.get("topology_changes", []))
    for e in graph.by_type("topology_change"):
        if usable(e) and e.payload["subject"] in wanted:
            if e.payload["kind"] == "SERVICE_DISAPPEARED":
                sympt.setdefault(e.payload["subject"], []).append(e)
            elif e.payload["kind"] == "EDGE_BROKEN":
                sympt.setdefault(e.payload["subject"].split("->")[0], []).append(e)
    for s in correlation["affected_services"]:
        if s not in sympt:
            missing.append(f"affected service {s} has no symptom evidence in the evidence graph; it is not counted as observed impact")
    affected = sorted(sympt)
    first = {s: min(_t(e.observed_at) for e in v) for s, v in sympt.items()}

    # ---- evidenced dependencies (ACTIVE edges only, validated through a SUPPORTED depends_on claim)
    dep: dict[str, dict[str, str]] = {}
    for e in graph.by_type("topology_edge"):
        if not usable(e):
            continue
        try:
            graph.claim_dict("depends_on", e.payload["source"], e.payload["target"], [e.evidence_id])
        except ClaimRejected:
            continue
        dep.setdefault(e.payload["source"], {})[e.payload["target"]] = e.evidence_id
    topo_ok = bool(dep) and correlation.get("topology_available", True)
    if not topo_ok:
        missing.append("topology is unavailable: dependency-based (predicted) impact and propagation cannot be assessed")
    elif correlation.get("topology_stale"):
        missing.append("topology is stale: predicted impact may be out of date")

    rev: dict[str, list[str]] = {}
    for s, ts in dep.items():
        for t in ts:
            rev.setdefault(t, []).append(s)

    def dependents(roots: set[str]) -> dict[str, tuple[int, tuple[str, ...], str]]:
        """service -> (hops, edge evidence ids on the path, the root it depends on); breadth-first over evidenced edges, <= max_hops."""
        out: dict[str, tuple[int, tuple[str, ...], str]] = {}
        q = deque((r, 0, (), r) for r in sorted(roots))
        while q:
            cur, h, path, root = q.popleft()
            if h == cfg["max_hops"]:
                continue
            for s in sorted(rev.get(cur, ())):
                if s not in roots and s not in out:
                    p2 = path + (dep[s][cur],)
                    out[s] = (h + 1, p2, root); q.append((s, h + 1, p2, root))
        return out

    suspect = (rca or {}).get("primary_suspect")
    roots = set(affected) | ({suspect} if suspect else set())
    at_risk = dependents(roots)                      # roots include every symptomatic service, so at-risk services are never already symptomatic

    # ---- declared catalog
    services_cat = cat["services"]
    for s in affected:
        if s not in services_cat:
            missing.append(f"no catalog entry for {s}: its criticality is unknown and adds no points")
    caps = cat["capabilities"]
    obs_caps = {n: c for n, c in sorted(caps.items()) if set(c["path"]) & set(affected)}
    pred_caps = {n: c for n, c in sorted(caps.items()) if n not in obs_caps and set(c["path"]) & set(at_risk)}

    # ---- SLO breaches (observed values vs declared thresholds)
    breaches: list[tuple[str, Evidence, str]] = []
    for s in affected:
        for e in sympt[s]:
            if e.evidence_type != "anomaly":
                continue
            lim = slo["slos"].get(e.payload["metric"])
            if not lim:
                continue
            v = e.payload["observed_value"]
            if "max" in lim and v > lim["max"]:
                breaches.append((s, e, f"{e.payload['metric']} {v:g} exceeds the declared SLO max {lim['max']:g}"))
            elif "min" in lim and v < lim["min"]:
                breaches.append((s, e, f"{e.payload['metric']} {v:g} is below the declared SLO min {lim['min']:g}"))

    known = set(services_cat) | set(affected) | {x for d in dep.values() for x in d} | set(dep)
    blast = round(min(1.0, (len(affected) + len(at_risk)) / len(known)), 4) if known else 0.0

    # ---- factors (every point is explained)
    F: list[Factor] = []
    sev_e = max((e for s in affected for e in sympt[s] if e.evidence_type == "anomaly"), key=lambda e: (SEVERITY_ORDER[e.payload["severity"]], e.evidence_id), default=None)
    if sev_e is not None:
        sv = sev_e.payload["severity"]
        F.append(Factor("anomaly_severity", pts["anomaly_severity"][sv], "observed", f"strongest observed anomaly is '{sv}' ({sev_e.payload['metric']} on {sev_e.payload['service_id']})", (sev_e.evidence_id,)))
    if breaches:
        F.append(Factor("slo_breach", pts["slo_breach"], "observed", f"{len(breaches)} SLO breach(es): " + "; ".join(f"{s}: {r}" for s, _, r in breaches), tuple(sorted({e.evidence_id for _, e, _ in breaches}))))
    cf_obs = {n: c for n, c in obs_caps.items() if c["customer_facing"]}
    cf_pred = {n: c for n, c in pred_caps.items() if c["customer_facing"]}
    if cf_obs:
        ev = {e.evidence_id for c in cf_obs.values() for s in set(c["path"]) & set(affected) for e in sympt[s]}
        F.append(Factor("customer_facing_observed", pts["customer_facing_observed"], "observed", "customer-facing capability with a symptomatic service on its declared path: " + ", ".join(cf_obs), tuple(sorted(ev))))
    elif cf_pred:
        F.append(Factor("customer_facing_predicted", pts["customer_facing_predicted"], "predicted", "customer-facing capability whose path includes a service that depends on an affected service (no symptom there yet): " + ", ".join(cf_pred)))
    crit = max(((_crit_rank(cat, services_cat.get(s, {}).get("criticality")), s) for s in affected), default=(-1, None))
    if crit[0] >= 0:
        cn = cat["criticality_order"][crit[0]]
        if pts["criticality"].get(cn, 0):
            F.append(Factor("criticality", pts["criticality"][cn], "observed", f"{crit[1]} is declared '{cn}' in the service catalog and is symptomatic", tuple(sorted(e.evidence_id for e in sympt[crit[1]]))))
    if blast >= cfg["blast_radius_high"]:
        F.append(Factor("blast_radius", pts["blast_radius_at_least_half"], "predicted", f"blast radius {blast:.2f} >= {cfg['blast_radius_high']:g} ({len(affected)} affected + {len(at_risk)} at risk of {len(known)} known services)"))
    prop = []
    for c in affected:
        for d, (h, path, root) in dependents({c}).items():
            if d in first and root == c and (first[d] - first[c]).total_seconds() > cfg["propagation_tolerance_s"]:
                prop.append((c, d, path))
    if prop:
        F.append(Factor("observed_propagation", pts["observed_propagation"], "observed", "symptoms spread along evidenced dependencies: " + "; ".join(f"{c} -> {d}" for c, d, _ in prop),
                        tuple(sorted({x for c, d, path in prop for x in path} | {e.evidence_id for c, d, _ in prop for s in (c, d) for e in sympt[s]}))))
    total = sum(f.points for f in F)
    th = cfg["thresholds"]
    priority = "HIGH" if total >= th["high"] else "MEDIUM" if total >= th["medium"] else "LOW"
    target = contracts_target(priority)

    # ---- observed impact (evidence-backed)
    observed = []
    for s in affected:
        for e in sorted(sympt[s], key=lambda x: x.evidence_id):
            observed.append({"description": e.summary if e.evidence_type != "anomaly" else f"{e.payload['metric']} on {s} deviated {e.payload['deviation']:+.2f} sigma (observed {e.payload['observed_value']:g}, expected {e.payload['expected_value']:g})",
                             "evidence_refs": [e.evidence_id]})
    for s, e, r in breaches:
        observed.append({"description": f"SLO breach on {s}: {r}", "evidence_refs": [e.evidence_id]})
    for n, c in cf_obs.items():
        refs = sorted({e.evidence_id for s in set(c["path"]) & set(affected) for e in sympt[s]})
        observed.append({"description": f"capability '{n}' degraded: {', '.join(sorted(set(c['path']) & set(affected)))} on its declared path show symptoms", "evidence_refs": refs})
    # ---- predicted impact (basis, never evidence_refs)
    predicted = []
    for s, (h, path, root) in sorted(at_risk.items()):
        predicted.append({"description": f"{s} may degrade if {root} stays unhealthy", "basis": f"{s} depends on {root} within {h} hop(s) over evidenced edge(s) {', '.join(graph.get(p).source_ref for p in path)}"})
    for n, c in pred_caps.items():
        predicted.append({"description": f"capability '{n}' may degrade", "basis": f"declared path services {', '.join(sorted(set(c['path']) & set(at_risk)))} depend on affected services"})

    # most critical observed capability names the business impact (ties -> alphabetical)
    cap_name = sorted(obs_caps, key=lambda n: (-_crit_rank(cat, caps[n]["criticality"]), n))[0] if obs_caps else None
    rationale = [f"{f.name} [{f.kind.upper()}] +{f.points}: {f.reason}" for f in F]
    if not F:
        rationale.append("no priority factor applies: no observed impact could be established")
    rationale.append(f"total {total} point(s) -> {priority} (HIGH >= {th['high']}, MEDIUM >= {th['medium']}); response target {target} min is a TARGET for first response, not a repair-time estimate")
    rationale += [f"limitation: {m}" for m in sorted(set(missing))]
    payload = {"priority": priority, "response_target_minutes": target, "affected_services": affected,
               "customer_path": list(caps[cap_name]["path"]) if cap_name else [], "blast_radius": blast, "business_capability": cap_name,
               "priority_rationale": rationale, "observed_impact": observed, "predicted_impact": predicted}
    res = ImpactResult(payload, F, total, sorted(set(missing)), excluded, cfg["version"])
    problems = validate_result(payload, graph)
    if problems:
        raise ImpactRejected(problems)
    return res


def contracts_target(priority: str) -> int:
    return impact_rules._targets()[priority]


def validate_result(payload: dict, graph: EvidenceGraph) -> list[str]:
    """Everything that must hold before an IMPACT_RESULT may be emitted (problems; empty = ok)."""
    try:
        contracts.validate("events/impact_result.schema.json", payload)
    except contracts.ContractViolation as e:
        return [f"schema: {e}"]
    out = impact_rules.check(payload)
    for i, o in enumerate(payload["observed_impact"]):
        for r in o["evidence_refs"]:
            e = graph.get(r)
            if e is None:
                out.append(f"observed_impact[{i}]: evidence ref {r!r} does not resolve")
            elif is_ground_truth(e):
                out.append(f"observed_impact[{i}]: evidence {r!r} is scenario ground truth and may not be an impact signal")
    return out
