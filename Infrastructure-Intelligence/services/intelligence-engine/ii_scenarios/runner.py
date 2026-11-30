"""Run a scenario through the REAL pipeline: telemetry store -> z-score detector -> correlator -> evidence graph -> RCA -> impact, emitting the
contract events through a caller-supplied emit() (the platform's ingestion path; there is no side door). Ground truth is attached as
evaluation_context evidence and is never read by any engine. The recovery phase re-derives the same deterministic timeline (so it works after a
restart), applies the mitigation, and verifies recovery from observed telemetry only."""
from __future__ import annotations
import math
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from ii_intel import contracts as ii_contracts
from ii_intel.anomaly import AnomalyEngine, load_config
from ii_intel.correlation import Correlator, correlate_and_emit
from ii_intel.evidence import EvidenceGraph, builders as B
from ii_intel.impact import impact_and_emit
from ii_intel.rca import rca_and_emit
from ii_intel.rca.pipeline import build_evidence_event
from ii_intel.telemetry import ServiceResolver, TelemetryStore
from ii_intel.topology import TopologyGraph
from .contract import DEFAULT_DURATION_S, Scenario
from .model import Effect, change_spec, compile_effects, monitored_series, topology_spec
from .simulate import Recovery, group, iso, samples_for_tick
from .world import World

NS = uuid.UUID("6f0a2f0e-5a63-4c55-9a3e-5f1c2b9b7d10")
STABILITY_WINDOW_S = 120
DEFAULT_DECAY_S = 30.0


def _dt(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)


@dataclass
class Plan:
    scenario: Scenario
    params: dict
    world: World
    effects: list[Effect]
    change: dict | None
    topology: dict
    series: list[tuple]
    n_baseline: int
    n_fault: int
    seed: str

    @property
    def fault_start_tick(self) -> int:
        return self.n_baseline

    @property
    def n_detect(self) -> int:
        return self.n_baseline + self.n_fault


def build_plan(scn: Scenario, params: dict | None, world: World | None = None) -> Plan:
    """The noise seed is DETERMINISTIC (scenario id + the validated 'seed' parameter), never the run id: the same request always yields the same telemetry."""
    world = world or World()
    p = scn.validate_parameters(params)
    effects = compile_effects(scn.d["signal_model"], p, world)
    n_fault = max(1, math.ceil(scn.duration_s(p) / world.tick_s))
    return Plan(scn, p, world, effects, change_spec(scn.d["signal_model"], p, world), topology_spec(scn.d["signal_model"], p),
                monitored_series(effects, world), world.baseline_ticks, n_fault, f"{scn.id}|{p['seed']}")


def verify_window_ticks(world: World, decay_s: float = DEFAULT_DECAY_S) -> int:
    return math.ceil((decay_s + STABILITY_WINDOW_S + 45 + 45) / world.tick_s)


class SimFeed:
    """Deterministic simulated telemetry. source='simulation' => every sample, anomaly and evidence item carries provenance 'simulated'."""
    source = "simulation"

    def __init__(self, plan: Plan, t0: datetime, rec: Recovery | None = None):
        self.plan, self.t0, self.rec = plan, t0, rec
        self.by_series = group(plan.effects)

    def samples(self, i: int) -> list[dict]:
        p = self.plan
        return samples_for_tick(p.world, p.series, self.by_series, p.seed, i, self.t0, p.fault_start_tick, self.rec, self.source)


@dataclass
class Step:
    anomalies: list = field(default_factory=list)
    recovered: list = field(default_factory=list)


class Sim:
    """Steps the world one tick at a time through the real telemetry store + detector."""

    def __init__(self, plan: Plan, t0: datetime, feed=None, detector_overrides: dict | None = None, id_salt: str = ""):
        self.plan, self.t0 = plan, t0
        self.feed = feed or SimFeed(plan, t0)
        self.now = t0
        cfg = load_config(); cfg.update(detector_overrides or {}); cfg["id_salt"] = id_salt          # the run id: anomaly ids are per RUN (two runs in the same tick must not collide)
        self.store = TelemetryStore(ServiceResolver(set(plan.world.services)), clock=lambda: self.now + timedelta(seconds=1))
        self.engine = AnomalyEngine(self.store, config=cfg)
        self.tick = -1
        self.anomalies: list = []
        self.recovered_at: dict = {}
        self.reopened: list = []
        self.first_anomaly: dict = {}

    def ts(self, i: int) -> str:
        return iso(self.t0 + timedelta(seconds=self.plan.world.tick_s * i))

    def advance_to(self, last_tick: int, phase_start_tick: int | None = None) -> None:
        while self.tick < last_tick:
            self.step()

    def step(self) -> Step:
        self.tick += 1
        i = self.tick
        self.now = self.t0 + timedelta(seconds=self.plan.world.tick_s * i)
        for raw in self.feed.samples(i):
            r = self.store.ingest_raw(raw)
            if r.status != "ACCEPTED":
                raise RuntimeError(f"world telemetry must be accepted: {r}")
        out, now = Step(), self.ts(i)
        for k in self.store.series_keys():
            r = self.engine.evaluate_series(k, now)
            if r.anomaly is not None:
                out.anomalies.append(r.anomaly)
                if k in self.recovered_at:
                    self.reopened.append((k, now))
                self.first_anomaly.setdefault(k, r.anomaly.window_end)
            elif r.status == "RECOVERED":
                self.recovered_at[k] = now
                out.recovered.append(k)
        self.anomalies.extend(out.anomalies)
        return out


@dataclass
class DetectOutcome:
    fault_start: str
    t_end: str
    anomalies: list
    incident_id: str | None
    incident_ids: dict
    correlation: dict | None
    rca: dict | None
    impact: dict | None
    events_emitted: int
    raw_alerts: int
    topology_stale: bool
    first_anomaly: dict
    baseline_false_positives: int
    run_context: dict


def _topology(plan: Plan, fault_start: datetime) -> TopologyGraph:
    g = TopologyGraph(900)
    g.update(plan.world.snapshot(iso(fault_start - timedelta(seconds=30 + plan.topology["stale_age_s"]))))
    return g


def run_detection(plan: Plan, run_id: str, now: datetime, emit, detector_overrides: dict | None = None, feed_factory=None) -> tuple[DetectOutcome, Sim]:
    """Inject (simulated), observe, detect, correlate, build evidence, RCA, impact. emit(event) -> incident_id|None."""
    tick = plan.world.tick_s
    last = plan.n_detect - 1
    t_end = datetime.fromtimestamp((int(now.timestamp()) // tick) * tick, tz=timezone.utc)
    t0 = t_end - timedelta(seconds=tick * last)
    fault_start = t0 + timedelta(seconds=tick * plan.fault_start_tick)
    sim = Sim(plan, t0, feed=feed_factory(plan, t0) if feed_factory else None, detector_overrides=detector_overrides, id_salt=run_id)
    topo = _topology(plan, fault_start)
    corr = Correlator(topo)
    chain_events: list[dict] = []
    incident_of: dict[str, str] = {}
    results: dict[str, dict] = {}
    emitted = 0

    def send(ev: dict):
        nonlocal emitted
        iid = emit(ev); emitted += 1
        return iid

    pre_fp = 0
    for _ in range(plan.n_detect):
        st = sim.step()
        for a in sorted(st.anomalies, key=lambda a: (a.window_end, a.service_id, a.metric)):
            if _dt(a.window_end) < fault_start:
                pre_fp += 1
            for ev in correlate_and_emit(corr, a, scenario_run_id=run_id):
                iid = send(ev)
                if ev["event_type"] == "ANOMALY_DETECTED":
                    if iid:
                        incident_of[ev["correlation_id"]] = iid
                else:
                    results[ev["payload"]["incident_candidate_id"]] = ev["payload"]
                chain_events.append(ev)
    # ---- evidence graph (everything the RCA/impact may use + the evaluation-context label they must ignore)
    g = EvidenceGraph()
    for a in sim.anomalies:
        g.add(B.from_anomaly(a.to_payload()))
    for te in topo.edges.values():
        g.add(B.from_topology_edge({"edge_id": te.edge_id, "source": te.source, "target": te.target, "remote_port": te.remote_port, "status": te.status.value,
                                    "observed_connections": te.last_observed_connections, "last_seen_at": te.last_seen_at}, provenance="simulated"))
    if plan.change:
        c = plan.change
        ce = {"change_id": str(uuid.uuid5(NS, f"change|{run_id}")), "kind": c["kind"], "service_id": c["service"],
              "occurred_at": iso(fault_start - timedelta(seconds=c["lead_s"])), "actor": c["actor"], "provenance": "simulated", "details": c["details"]}
        ii_contracts.validate("evidence/change_event.schema.json", ce)
        g.add(B.from_change_event(ce))
    gt = plan.scenario.d["ground_truth"]
    g.add(B.from_scenario_ground_truth(run_id, gt["root_cause"], gt.get("fault", plan.scenario.d["name"]), iso(fault_start)))
    # ---- incident-level intelligence, once the fault has been observed for its whole window
    final = sorted(results.values(), key=lambda r: (-len(r["anomaly_ids"]), r["incident_candidate_id"]))
    rca = impact = corr_main = None
    main_iid = None
    for res in final:
        cand = res["incident_candidate_id"]
        iid = incident_of.get(cand)
        if not iid:
            continue
        for ev in (e for e in g.all() if e.evidence_type == "scenario_ground_truth"):
            send(build_evidence_event(ev, incident_id=iid, correlation_id=iid, occurred_at=iso(t_end)))
        rca_res, rca_events = rca_and_emit(g, res, incident_id=iid)
        for ev in rca_events:
            send(ev)
        imp_res, imp_events = impact_and_emit(g, res, incident_id=iid, rca=rca_res.payload)
        for ev in imp_events:
            send(ev)
        if main_iid is None:
            main_iid, rca, impact, corr_main = iid, rca_res.payload, imp_res.payload, res
    return DetectOutcome(iso(fault_start), iso(t_end), list(sim.anomalies), main_iid, incident_of, corr_main, rca, impact, emitted,
                         len(sim.anomalies), bool(corr_main and corr_main.get("topology_stale")), {f"{k[0]}:{k[1]}": v for k, v in sim.first_anomaly.items()}, pre_fp,
                         {"incident_candidates": len(results)}), sim


@dataclass
class Verification:
    verified: bool
    state: str                                  # VERIFIED | NOT_RECOVERED | REGRESSED | INSUFFICIENT_EVIDENCE | CRITERIA_FAILED
    observations: list
    unrecovered: list
    regressed: list
    recovered_at: str | None
    stability_window_s: int
    window_observed_s: float


def run_recovery(plan: Plan, run_id: str, t0: datetime, decay_s: float = DEFAULT_DECAY_S, detector_overrides: dict | None = None, feed_factory=None) -> Verification:
    """Re-derive the same timeline, apply mitigation right after the observation window, keep observing, and verify from telemetry ONLY."""
    tick = plan.world.tick_s
    rec = Recovery(at_s=plan.n_fault * tick, decay_s=decay_s)
    sim = Sim(plan, t0, feed=feed_factory(plan, t0, rec) if feed_factory else SimFeed(plan, t0, rec), detector_overrides=detector_overrides, id_salt=run_id)
    sim.advance_to(plan.n_detect - 1)
    opened = {k for k in sim.first_anomaly}
    n_verify = verify_window_ticks(plan.world, decay_s)
    sim.advance_to(plan.n_detect - 1 + n_verify)
    return verify(plan, sim, opened, n_verify)


def _baseline_stats(sim: Sim, key: tuple, plan: Plan) -> tuple[float, float]:
    pts = [p.value for p in sim.store.window(*key[:2], sim.ts(0), sim.ts(plan.fault_start_tick), dict(key[2]), key[3]).points]
    n = len(pts)
    mean = sum(pts) / n
    return mean, (sum((x - mean) ** 2 for x in pts) / max(1, n - 1)) ** 0.5


def verify(plan: Plan, sim: Sim, opened: set, n_verify: int) -> Verification:
    """Verdict from OBSERVED telemetry after mitigation. Only what happens at/after the mitigation instant counts: a fault that flapped
    (recovered and re-fired) BEFORE mitigation is not a regression; a fault that comes back AFTER it is."""
    from ii_intel.telemetry.models import load_registry
    cfg, reg = sim.engine.cfg, load_registry()["metrics"]
    obs, tick = [], plan.world.tick_s
    end_tick = sim.tick
    mit_s = plan.n_fault * tick + plan.fault_start_tick * tick                  # seconds after t0 when mitigation is applied
    mit_ts = iso(sim.t0 + timedelta(seconds=mit_s))
    unrecovered = sorted(f"{k[0]}:{k[1]}" for k in sim.engine.active_episodes())
    regressed = sorted({f"{k[0]}:{k[1]}" for k, ts in sim.reopened if ts >= mit_ts})
    after = {k: ts for k, ts in sim.recovered_at.items() if ts >= mit_ts}
    last_recovered = max(after.values()) if after else None
    for k in sorted(opened):
        name = f"{k[0]}:{k[1]}"
        quiet = name not in unrecovered and name not in regressed
        obs.append({"check": "series_recovered", "subject": name, "ok": quiet,
                    "detail": (f"recovered at {after[k]}" if k in after else "back to normal by the time of mitigation") if quiet
                    else ("still anomalous" if name in unrecovered else "the fault came BACK after mitigation")})
    since = max(mit_ts, last_recovered) if last_recovered else mit_ts           # nothing to wait for if nothing was anomalous at mitigation
    stable_s = (end_tick * tick) - (_dt(since) - sim.t0).total_seconds()
    ok_stability = stable_s >= STABILITY_WINDOW_S
    obs.append({"check": "stability_window", "subject": "all series", "ok": bool(ok_stability),
                "detail": f"{stable_s:.0f}s without a new anomaly since {'the last recovery' if last_recovered else 'mitigation'} (required {STABILITY_WINDOW_S}s)"})
    crit_ok = True
    for c in plan.scenario.d["recovery_evidence"]:
        name = f"{c['service_id']}:{c['metric']}"
        cand = [k for k in sim.store.series_keys() if k[0] == c["service_id"] and k[1] == c["metric"]]
        plain = [k for k in cand if not any(l[0] == "peer" for l in k[2])]
        cand = plain or cand                       # edge metrics exist only per peer: EVERY observed peer series must satisfy the criterion
        if not cand:
            obs.append({"check": "criterion", "subject": name, "ok": False, "detail": "series is not being observed (missing evidence)"})
            crit_ok = False
            continue
        for key in cand:
            sub = name + "".join(f"[{l[0]}={l[1]}]" for l in key[2] if l[0] == "peer")
            tail = [p.value for p in sim.store.window(key[0], key[1], sim.ts(end_tick - 3), sim.ts(end_tick + 1), dict(key[2]), key[3]).points]
            v = sum(tail) / len(tail) if tail else float("nan")
            if c["predicate"] == "within_baseline":
                mean, std = _baseline_stats(sim, key, plan)
                tol = max(3 * std, cfg["epsilon_rel"] * abs(mean), reg[key[1]]["detector"]["min_abs_deviation"])
                ok = abs(v - mean) <= tol; detail = f"last-4 mean {v:g} vs healthy {mean:g} +-{tol:g}"
            elif c["predicate"] == "at_most":
                ok = v <= c["value"]; detail = f"last-4 mean {v:g} must be <= {c['value']:g}"
            else:
                ok = v >= c["value"]; detail = f"last-4 mean {v:g} must be >= {c['value']:g}"
            crit_ok &= bool(ok)
            obs.append({"check": "criterion", "subject": sub, "ok": bool(ok), "detail": detail})
    if regressed:
        state = "REGRESSED"                                                   # recovered, then the fault came back: the more specific (and serious) statement
    elif unrecovered:
        state = "NOT_RECOVERED"
    elif not ok_stability:
        state = "INSUFFICIENT_EVIDENCE"
    elif not crit_ok:
        state = "CRITERIA_FAILED"
    else:
        state = "VERIFIED"
    return Verification(state == "VERIFIED", state, obs, unrecovered, regressed, last_recovered, STABILITY_WINDOW_S, n_verify * tick)
