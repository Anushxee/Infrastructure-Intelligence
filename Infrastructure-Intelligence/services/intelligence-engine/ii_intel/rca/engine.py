"""Deterministic root-cause analysis over the EvidenceGraph (Stage 8). No ML, no LLM, no wall clock, no randomness.

Input : an EvidenceGraph (Stage 7) + one CORRELATION_RESULT payload (the group to explain).
Output: RCA_RESULT payload - ranked hypotheses, each with score, heuristic confidence, generated reasons and resolvable evidence_refs;
        explicit CONFIDENT / PLAUSIBLE / UNCERTAIN; missing_evidence. A suspect is named ONLY when the evidence supports one.

Hard rules (each has a test):
  * scenario ground truth (evidence_type scenario_ground_truth, payload.use == evaluation_context, change kind scenario_action) is never read as a signal
  * a signal with value > 0 must carry evidence ids; a hypothesis with no evidence is not created
  * every dependency used was validated as a SUPPORTED `depends_on` claim (ACTIVE edge evidence) through EvidenceGraph.claim_dict
  * ties, weak or missing evidence => UNCERTAIN and primary_suspect = null; stale/unavailable topology can never yield CONFIDENT
"""
from __future__ import annotations
import uuid
from collections import deque
from datetime import datetime, timezone

from ii_shared import contracts, rca_rules
from ..evidence import EvidenceGraph, ClaimRejected
from ..evidence.models import Evidence, weakest, is_ground_truth
from .models import RCA_NS, SIGNALS, Hypothesis, RcaResult, Signal, load_config


class RcaRejected(ValueError):
    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("; ".join(problems))


def _t(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


_is_ground_truth = is_ground_truth


class _Facts:
    """Everything the signals need, derived once from the graph + correlation payload."""

    def __init__(self, graph: EvidenceGraph, corr: dict, cfg: dict):
        self.cfg, self.graph, self.corr = cfg, graph, corr
        self.excluded = sorted(e.evidence_id for e in graph.all() if _is_ground_truth(e))
        usable = lambda e: e is not None and not _is_ground_truth(e)
        self.missing: list[str] = []
        # --- symptoms: service -> list[(time, Evidence)]
        self.symptoms: dict[str, list[tuple[datetime, Evidence]]] = {}
        for aid in corr["anomaly_ids"]:
            e = graph.get(aid)
            if e is None or e.evidence_type != "anomaly" or not usable(e):
                self.missing.append(f"anomaly {aid} named by the correlation result is not in the evidence graph")
                continue
            self.symptoms.setdefault(e.payload["service_id"], []).append((_t(e.observed_at), e))
        wanted = set(corr.get("topology_changes", []))
        for e in graph.by_type("topology_change"):
            if not usable(e) or e.payload["subject"] not in wanted:
                continue
            kind, subj = e.payload["kind"], e.payload["subject"]
            if kind == "SERVICE_DISAPPEARED":
                self.symptoms.setdefault(subj, []).append((_t(e.observed_at), e))
            elif kind == "EDGE_BROKEN":
                self.symptoms.setdefault(subj.split("->")[0], []).append((_t(e.observed_at), e))
        for s in corr["affected_services"]:
            if s not in self.symptoms:
                self.missing.append(f"affected service {s} has no symptom evidence in the evidence graph")
        self.first = {s: min(t for t, _ in v) for s, v in self.symptoms.items()}
        # --- dependencies: only SUPPORTED depends_on claims (ACTIVE edge evidence). dep[source] = {target: evidence_id}
        self.dep: dict[str, dict[str, str]] = {}
        seen_status: dict[str, set[str]] = {}
        for e in graph.by_type("topology_edge"):
            if not usable(e):
                continue
            seen_status.setdefault(e.source_ref, set()).add(e.payload["status"])
            try:
                graph.claim_dict("depends_on", e.payload["source"], e.payload["target"], [e.evidence_id])
            except ClaimRejected:
                continue                                  # BROKEN / UNOBSERVED observations do not show a live dependency
            self.dep.setdefault(e.payload["source"], {})[e.payload["target"]] = e.evidence_id   # later ACTIVE observation of the same edge wins
        for ref, st in sorted(seen_status.items()):
            if "ACTIVE" not in st:
                self.missing.append(f"dependency {ref} was only ever seen {'/'.join(sorted(st))}; it is not counted as a dependency")
        self.topology_unavailable = (not corr.get("topology_available", True)) or not self.dep
        self.topology_stale = bool(corr.get("topology_stale")) and not self.topology_unavailable
        if self.topology_unavailable:
            self.missing.append("topology is unavailable: no usable dependency evidence, so centrality and coverage cannot be computed")
        elif self.topology_stale:
            self.missing.append("topology is stale: dependency knowledge may be out of date; confidence reduced and CONFIDENT is not allowed")
        # --- changes (only real change kinds; scenario_action is ground truth and excluded)
        self.changes: dict[str, list[tuple[datetime, Evidence]]] = {}
        for e in graph.by_type("change_event"):
            if usable(e) and e.payload["kind"] in cfg["change_kinds_used"]:
                self.changes.setdefault(e.payload["service_id"], []).append((_t(e.observed_at), e))
        self.any_changes = bool(self.changes)
        if not self.any_changes:
            self.missing.append("no deployment/config change events available")
        self.services = sorted(set(self.symptoms) | {s for s in corr["affected_services"]} | set(self.dep) | {t for d in self.dep.values() for t in d})

    # reverse reachability over evidenced edges: dependents of `c` within max_hops -> (hops, path of (src,tgt) edges)
    def dependents(self, c: str) -> dict[str, tuple[int, tuple[tuple[str, str], ...]]]:
        out: dict[str, tuple[int, tuple]] = {}
        q = deque([(c, 0, ())])
        rev: dict[str, list[str]] = {}
        for s, ts in self.dep.items():
            for t in ts:
                rev.setdefault(t, []).append(s)
        while q:
            cur, h, path = q.popleft()
            if h == self.cfg["max_hops"]:
                continue
            for s in sorted(rev.get(cur, ())):
                if s != c and s not in out:
                    out[s] = (h + 1, path + ((s, cur),)); q.append((s, h + 1, path + ((s, cur),)))
        return out


def _signals(f: _Facts, c: str) -> tuple[list[Signal], dict]:
    cfg, w = f.cfg, f.cfg["weights"]
    sympt = sorted(f.symptoms)
    deps = f.dependents(c)
    own = c in f.symptoms
    sigs: list[Signal] = []
    flags = {"no_timing_comparison": False, "silent": not own}

    def edge_ids(dependents) -> tuple[str, ...]:
        return tuple(sorted({f.dep[s][t] for d in dependents for (s, t) in deps[d][1]}))

    # 1) temporal precedence ------------------------------------------------------------
    others = [s for s in sympt if s != c]
    if not own or not others:
        flags["no_timing_comparison"] = True
        why = "no symptom of its own to time" if not own else "no other symptomatic service to compare timing with"
        sigs.append(Signal("temporal_precedence", 0.0, w["temporal_precedence"], f"temporal precedence: 0 ({why})", {"compared": 0}))
    else:
        tc, tol, pts, det = f.first[c], cfg["temporal_tolerance_s"], [], []
        ev = {e.evidence_id for t_, e in f.symptoms[c] if t_ == tc}
        for o in others:
            dt = (f.first[o] - tc).total_seconds()
            pts.append(1.0 if dt > tol else 0.5 if abs(dt) <= tol else 0.0)
            det.append(f"{o} {'+' if dt >= 0 else ''}{dt:g}s")
        v = sum(pts) / len(pts)
        sigs.append(Signal("temporal_precedence", v, w["temporal_precedence"],
                           f"temporal precedence: first symptom of {c} at {_iso(tc)}; later/earlier by (tolerance {tol}s): {', '.join(det)}",
                           {"first_symptom": _iso(tc), "offsets_s": det}, tuple(sorted(ev)) if v > 0 else ()))
    # 2) dependency centrality (structural) -----------------------------------------------
    n = max(len(f.services) - 1, 1)
    cv = min(1.0, sum(cfg["hop_decay"] ** (h - 1) for h, _ in deps.values()) / n) if deps else 0.0
    sigs.append(Signal("dependency_centrality", cv, w["dependency_centrality"],
                       f"dependency centrality: {len(deps)} service(s) depend on {c} within {cfg['max_hops']} hops ({', '.join(f'{d}@{deps[d][0]}' for d in sorted(deps)) or 'none'}) out of {n} others",
                       {"dependents": {d: deps[d][0] for d in sorted(deps)}}, edge_ids(deps) if cv > 0 else ()))
    # 3) symptom coverage ---------------------------------------------------------------------
    explained = sorted(({c} if own else set()) | (set(deps) & set(sympt)))
    covv = len(explained) / len(sympt) if sympt else 0.0
    ev = set()
    for s in explained:
        ev |= {e.evidence_id for _, e in f.symptoms[s]}
    ev |= set(edge_ids(set(explained) & set(deps)))
    sigs.append(Signal("symptom_coverage", covv, w["symptom_coverage"],
                       f"symptom coverage: {c} explains {len(explained)}/{len(sympt)} symptomatic service(s) ({', '.join(explained) or 'none'})",
                       {"explained": explained, "symptomatic": sympt}, tuple(sorted(ev)) if covv > 0 else ()))
    # 4) change correlation ---------------------------------------------------------------------
    best, first_any = (0.0, None), (min(f.first.values()) if f.first else None)
    if first_any is not None:
        for tch, e in f.changes.get(c, []):
            age = (first_any - tch).total_seconds()
            if -cfg["temporal_tolerance_s"] <= age <= cfg["change_lookback_s"]:
                val = max(0.0, 1 - max(age, 0) / cfg["change_lookback_s"])
                if val > best[0] or (val == best[0] and best[1] is not None and e.evidence_id < best[1].evidence_id):
                    best = (val, e)
    chg = best[1]
    sigs.append(Signal("change_correlation", best[0], w["change_correlation"],
                       (f"change correlation: {chg.payload['kind']} on {c} at {chg.observed_at}, before the first group symptom (lookback {cfg['change_lookback_s']}s)" if chg
                        else f"change correlation: no deployment/config change on {c} in the {cfg['change_lookback_s']}s before the first symptom"),
                       {"change": chg.evidence_id if chg else None}, (chg.evidence_id,) if chg and best[0] > 0 else ()))
    # 5) metric strength ------------------------------------------------------------------------------
    an = [e for _, e in f.symptoms.get(c, []) if e.evidence_type == "anomaly"]
    top = max(an, key=lambda e: (abs(e.payload["deviation"]), e.evidence_id), default=None)
    mv = min(1.0, abs(top.payload["deviation"]) / cfg["metric_reference_deviation"]) if top else 0.0
    mrefs = tuple(sorted({top.evidence_id, *(m.evidence_id for m in f.graph.derived_from(top.evidence_id))})) if top else ()
    sigs.append(Signal("metric_strength", mv, w["metric_strength"],
                       (f"metric strength: {top.payload['metric']} deviated {top.payload['deviation']:+.2f} sigma on {c} (reference {cfg['metric_reference_deviation']:g})" if top
                        else f"metric strength: no anomalous metric on {c}"), {"anomaly": top.evidence_id if top else None}, mrefs if mv > 0 else ()))
    assert all(s.evidence_ids for s in sigs if s.value > 0), "invariant: a positive signal must carry evidence"
    return sigs, flags


def analyze(graph: EvidenceGraph, correlation: dict, config: dict | None = None) -> RcaResult:
    cfg = config or load_config()
    f = _Facts(graph, correlation, cfg)
    # candidates also include dependencies (<= max_hops) of symptomatic services: root causes that are silent themselves
    reach: set[str] = set(f.symptoms)
    frontier = set(f.symptoms)
    for _ in range(cfg["max_hops"]):
        frontier = {t for s in frontier for t in f.dep.get(s, {})} - reach
        reach |= frontier
    cands = sorted(reach)
    hyps: list[Hypothesis] = []
    for c in cands:
        sigs, flags = _signals(f, c)
        score = round(sum(s.contribution for s in sigs), 4)
        refs = tuple(sorted({r for s in sigs for r in s.evidence_ids}))
        if score <= 0 or not refs:
            continue
        pens: list[tuple[str, float]] = []
        if f.topology_stale: pens.append(("topology_stale", cfg["completeness"]["topology_stale"]))
        if f.topology_unavailable: pens.append(("topology_unavailable", cfg["completeness"]["topology_unavailable"]))
        if flags["silent"]: pens.append(("silent_candidate", cfg["completeness"]["silent_candidate"]))
        elif flags["no_timing_comparison"]: pens.append(("no_timing_comparison", cfg["completeness"]["no_timing_comparison"]))
        if not f.any_changes: pens.append(("no_change_events", cfg["completeness"]["no_change_events"]))
        conf = score
        for _, p in pens:
            conf *= p
        conf = round(min(conf, score), 4)
        prov = weakest(graph.get(r).provenance for r in refs)
        reasons = [f"score {score:.4f} = sum(weight x signal); weights are documented tuned-on-50-simulated-scenarios values ({cfg['version']}), not validated"]
        reasons += [f"{s.reason} -> {s.value:.2f} x {s.weight:.2f} = {s.contribution:.3f}" for s in sigs]
        reasons.append("confidence " + (f"{conf:.4f} = score x " + " x ".join(f"{p:g} ({n})" for n, p in pens) if pens else f"{conf:.4f} = score (no completeness penalty)") + " (heuristic, not calibrated)")
        reasons.append(f"evidence provenance (weakest): {prov}")
        if flags["silent"]:
            f.missing.append(f"no symptom evidence about {c} itself (silent dependency): hypothesis rests on topology and dependents only")
        hyps.append(Hypothesis(c, score, conf, tuple(sigs), tuple(reasons), refs, prov, c in f.symptoms, tuple(pens)))
    hyps.sort(key=lambda h: (-h.score, h.entity_id))
    hyps = hyps[:cfg["max_hypotheses"]]
    state, suspect, th = _decide(hyps, f, cfg)
    if not hyps:
        f.missing.append("no hypothesis has supporting evidence")
    elif state == "UNCERTAIN":
        f.missing.append(_uncertain_reason(hyps, th))
    for m in graph.missing_items():
        f.missing.append(f"{m.kind}: {m.detail}")
    cid = correlation["incident_candidate_id"]
    payload = {"primary_suspect": suspect, "confidence_state": state,
               "hypotheses": [{"hypothesis_id": str(uuid.uuid5(RCA_NS, f"{cid}|{h.entity_id}")), "entity_id": h.entity_id, "score": h.score, "confidence": h.confidence,
                               "reasons": list(h.reasons), "evidence_refs": list(h.evidence_ids)} for h in hyps],
               "evidence": [{"type": t, "ref": r} for t, r in sorted({(graph.get(r).evidence_type, r) for h in hyps for r in h.evidence_ids})],
               "missing_evidence": sorted(set(f.missing))}
    res = RcaResult(payload, hyps, f.excluded, cfg["version"])
    problems = validate_result(payload, graph)
    if problems:                                          # the engine must never emit something its own validator rejects
        raise RcaRejected(problems)
    return res


def _decide(hyps, f: _Facts, cfg) -> tuple[str, str | None, dict]:
    th = cfg["thresholds"]
    if not hyps:
        return "UNCERTAIN", None, th
    top, second = hyps[0], (hyps[1] if len(hyps) > 1 else None)
    margin = top.score - second.score if second else 1.0
    if margin < th["tie_margin"]:
        return "UNCERTAIN", None, th
    if (top.score >= th["confident_score"] and margin >= th["confident_margin"] and top.positive_signals >= 3 and top.own_symptoms
            and top.confidence >= th["confident_score"] and not f.topology_stale and not f.topology_unavailable):
        return "CONFIDENT", top.entity_id, th
    if top.confidence >= th["plausible_score"] and top.positive_signals >= th["min_signals"]:
        return "PLAUSIBLE", top.entity_id, th
    return "UNCERTAIN", None, th


def _uncertain_reason(hyps, th) -> str:
    top = hyps[0]
    if len(hyps) > 1 and top.score - hyps[1].score < th["tie_margin"]:
        return f"tie: {top.entity_id} ({top.score:.4f}) and {hyps[1].entity_id} ({hyps[1].score:.4f}) are within {th['tie_margin']} - no root cause is named"
    return (f"evidence is insufficient to name a root cause: best candidate {top.entity_id} has confidence {top.confidence:.4f} "
            f"(< {th['plausible_score']}) from {top.positive_signals} positive signal(s) (need >= {th['min_signals']})")


def validate_result(payload: dict, graph: EvidenceGraph) -> list[str]:
    """Everything that must hold before an RCA_RESULT may be emitted. Returns problems (empty = ok)."""
    try:
        contracts.validate("events/rca_result.schema.json", payload)
    except contracts.ContractViolation as e:
        return [f"schema: {e}"]
    out = rca_rules.check(payload)
    types = {x["ref"]: x["type"] for x in payload["evidence"]}
    for h in payload["hypotheses"]:
        tag, supports = f"hypothesis {h['entity_id']}", False
        for r in h["evidence_refs"]:
            e = graph.get(r)
            if e is None:
                out.append(f"{tag}: evidence ref {r!r} does not resolve"); continue
            if _is_ground_truth(e):
                out.append(f"{tag}: evidence {r!r} is scenario ground truth and may not be used as a root-cause signal"); continue
            if types.get(r) not in (None, e.evidence_type):
                out.append(f"{tag}: evidence {r!r} is typed {types.get(r)!r} but is {e.evidence_type!r}")
            supports = supports or h["entity_id"] in e.services()
        if h["evidence_refs"] and not supports:
            out.append(f"{tag}: none of its evidence is about {h['entity_id']}")
    return out
