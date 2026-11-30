"""Stage 14 - the 50 scenario contracts and the reusable engine (pure: no database, no browser)."""
import copy, json, re
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from spec_names import SPEC_FLAT
from ii_scenarios import judge as J
from ii_scenarios.contract import ParameterError, Scenario, ScenarioError, _check, load_all
from ii_scenarios.families import FAMILIES, family_of
from ii_scenarios.model import ModelError, compile_effects
from ii_scenarios.runner import Sim, build_plan, run_detection, run_recovery
from ii_scenarios.world import World

ROOT = Path(__file__).resolve().parents[2]
SC = load_all()
IDS = sorted(SC)
WORLD = World()
T0 = datetime(2026, 10, 20, 10, 0, 0, tzinfo=timezone.utc)
NOW = datetime(2026, 10, 20, 12, 0, 0, tzinfo=timezone.utc)


def d(sid):
    return copy.deepcopy(SC[sid].d)


# ================================================================ the exact 50
def test_exactly_the_fifty_specified_scenarios_with_their_exact_names_and_categories():
    assert IDS == [f"F{i:02d}" for i in range(1, 51)]
    assert {k: (v.d["name"], v.d["category"]) for k, v in SC.items()} == SPEC_FLAT
    reg = json.loads((ROOT / "scenarios" / "registry.json").read_text(encoding="utf-8"))
    assert sorted(r["scenario_id"] for r in reg["scenarios"]) == IDS


FIELDS = ["scenario_id", "name", "category", "description", "risk_level", "injector_type", "parameters", "expected_signals", "expected_signal_chain", "ground_truth", "recovery",
          "validation", "recovery_required", "verification_required", "expected_affected_services", "expected_impact", "expected_priority", "response_target_minutes",
          "developer_focus", "recovery_evidence", "evaluation_rules", "signal_model", "parameter_bounds", "execution_mode", "supported_modes", "classification", "challenge"]


@pytest.mark.parametrize("sid", IDS)
def test_every_scenario_has_the_complete_contract(sid):
    s = SC[sid].d
    for f in FIELDS:
        assert f in s and s[f] not in (None, "", [], {}), (sid, f)
    assert s["recovery_required"] is True and s["verification_required"] is True
    assert {"root_cause", "fault", "propagation"} <= set(s["ground_truth"]) and s["ground_truth"]["root_cause"] in WORLD.services
    assert s["response_target_minutes"] == {"HIGH": 10, "MEDIUM": 30, "LOW": 120}[s["expected_priority"]]
    assert len(s["recovery"]) >= 1 and len(s["expected_impact"]) >= 1 and len(s["developer_focus"]) > 20


# ================================================================ honesty: nothing here is physically injected
def test_every_scenario_is_declared_simulated_and_classification_is_derived_from_the_world():
    for sid, s in SC.items():
        assert s.d["execution_mode"] == "simulated" and s.d["supported_modes"] == ["simulated"], sid
        prim = [e for e in compile_effects(s.d["signal_model"], s.d["parameters"], WORLD) if e.origin == "primary"]
        real = all(not WORLD.is_simulated(e.service) for e in prim)
        assert s.d["classification"] == ("nimbus-real" if real else "simulated"), sid
    kinds = {s.d["classification"] for s in SC.values()}
    assert kinds == {"nimbus-real", "simulated"}                                  # both exist and the split is not hidden


def test_a_definition_that_claims_a_physical_mode_or_lies_about_its_target_is_rejected():
    bad = d("F01"); bad["execution_mode"] = "physical"; bad["supported_modes"] = ["physical"]
    with pytest.raises(ScenarioError, match="no physical injector|schema|enum"):
        _check(bad, WORLD)
    lie = d("F01"); lie["classification"] = "simulated"
    with pytest.raises(ScenarioError, match="nimbus-real"):
        _check(lie, WORLD)


# ================================================================ one reusable architecture
def test_ten_reusable_injector_families_each_serve_several_scenarios():
    assert len(FAMILIES) == 10
    use = {f: [sid for sid, s in SC.items() if family_of(s.d["injector_type"]).name == f] for f in FAMILIES}
    assert all(use.values()), {f: u for f, u in use.items() if not u}                 # every family is used
    assert sum(len(v) for v in use.values()) == 50 and max(len(v) for v in use.values()) <= 12


CODE_DIRS = [ROOT / "services", ROOT / "frontend", ROOT / "shared" / "python", ROOT / "scripts"]
ID_RE = re.compile(r"\bF(?:0[1-9]|[1-4][0-9]|50)\b")


def test_no_scenario_id_appears_in_any_code_backend_or_frontend():
    hits = []
    for base in CODE_DIRS:
        for f in base.rglob("*"):
            if f.is_file() and f.suffix in (".py", ".js", ".html", ".css", ".sh") and "__pycache__" not in f.parts:
                for i, line in enumerate(f.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                    if ID_RE.search(line):
                        hits.append(f"{f.relative_to(ROOT)}:{i}: {line.strip()[:80]}")
    assert hits == [], "scenario ids must live only in data: " + "; ".join(hits)


def test_the_scenarios_exercise_genuinely_different_reasoning_challenges():
    assert len({s.d["challenge"] for s in SC.values()}) == 50 and len({s.d["injector_type"] for s in SC.values()}) == 50
    prim = {e["metric"] for s in SC.values() for e in s.d["signal_model"]["primary"]}
    assert len(prim) >= 40, len(prim)
    sm = [s.d["signal_model"] for s in SC.values()]
    assert sum(1 for m in sm if m.get("change")) >= 5                                      # configuration / deployment changes
    assert sum(1 for m in sm if m.get("topology", {}).get("stale_age_s")) >= 1             # stale topology
    assert sum(1 for m in sm if any("edge" in p for p in m["primary"])) >= 5               # network asymmetry / edges
    assert sum(1 for m in sm if any(p.get("shape") == "intermittent" for p in m["primary"])) >= 1     # flapping
    assert sum(1 for m in sm if any(p.get("persist_after_recovery") or p.get("regress_after_s") is not None for p in m["primary"] + [x for pr in m.get("propagate", []) for x in pr["metrics"]])) >= 3
    assert sum(1 for m in sm if any(p.get("direction") == "explicit" for p in m.get("propagate", []))) >= 1               # effects that do not follow dependency direction
    assert sum(1 for s in SC.values() if s.rules["expected_verification"] == "not_verified") >= 3     # incomplete / regressing recovery
    assert sum(1 for s in SC.values() if s.rules.get("allow_uncertain_rca")) >= 1                    # genuinely ambiguous cases exist
    assert len({s.d["ground_truth"]["root_cause"] for s in SC.values()}) >= 8                       # many different root causes, not 50 x 'postgres down'


# ================================================================ parameter validation (bounded, typed)
@pytest.mark.parametrize("sid", IDS)
def test_parameters_are_validated_and_bounded(sid):
    s = SC[sid]
    assert s.validate_parameters(None) == {**s.d["parameters"], "seed": 0}
    for k, b in s.d["parameter_bounds"].items():
        assert s.validate_parameters({k: b["min"]})[k] == b["min"] and s.validate_parameters({k: b["max"]})[k] == b["max"]
        for bad in (b["min"] - 1e-6 * max(1, abs(b["min"])), b["max"] + 1e-6 * max(1, abs(b["max"]))):
            with pytest.raises(ParameterError, match="outside its bounds"):
                s.validate_parameters({k: bad})
        for junk in (True, "5", None, [1], {"a": 1}):
            with pytest.raises(ParameterError, match="must be a number"):
                s.validate_parameters({k: junk})
    for junk in ({"command": "rm -rf /"}, {"service": "ii-postgres"}, {"__proto__": 1}):
        with pytest.raises(ParameterError, match="not tunable"):
            s.validate_parameters(junk)
    for bad in (-1, 10000, 1.5, True, "1"):
        with pytest.raises(ParameterError, match="seed"):
            s.validate_parameters({"seed": bad})
    with pytest.raises(ParameterError):
        s.validate_parameters(["not", "an", "object"])


@pytest.mark.parametrize("sid", IDS)
def test_every_parameter_extreme_still_compiles_and_stays_within_the_family_duration_ceiling(sid):
    s = SC[sid]; fam = s.family
    for pick in ("min", "max"):
        p = s.validate_parameters({k: b[pick] for k, b in s.d["parameter_bounds"].items()})
        plan = build_plan(s, p)
        assert plan.effects and plan.n_fault * WORLD.tick_s <= fam.max_duration_s + WORLD.tick_s


# ================================================================ semantic validation at load time (a bad definition fails before any run)
def _must_fail(sid, mutate, match):
    bad = d(sid); mutate(bad)
    with pytest.raises(ScenarioError, match=match):
        _check(bad, WORLD)


def test_inconsistent_definitions_fail_at_load_time_not_mid_incident():
    _must_fail("F11", lambda x: x.update(risk_level="high"), "ceiling")
    _must_fail("F01", lambda x: x.update(expected_priority="LOW"), "does not match expected_priority|response_target")
    _must_fail("F01", lambda x: x["ground_truth"].update(root_cause="ii-nonexistent"), "not a service")
    _must_fail("F01", lambda x: x["expected_signals"].append("ii-postgres:db_deadlocks_per_min"), "never produced")
    _must_fail("F01", lambda x: x["signal_model"]["primary"][0].update(metric="made_up_metric"), "not in the metric registry")
    _must_fail("F01", lambda x: x["signal_model"]["primary"][0].update(service="ii-nonexistent"), "unknown service")
    _must_fail("F01", lambda x: x["parameter_bounds"]["duration_s"].update(max=99999), "ceiling|bounds")
    _must_fail("F01", lambda x: x["parameters"].update(duration_s=5), "outside its own bounds")
    _must_fail("F01", lambda x: x["evaluation_rules"].update(surprise=1), "unknown evaluation_rules|additional")
    _must_fail("F01", lambda x: x["evaluation_rules"].update(expected_verification="maybe"), "expected_verification")
    _must_fail("F01", lambda x: x.update(validation=["detect"]), "validation")
    _must_fail("F01", lambda x: x.update(recovery_required=False), "recovery")
    _must_fail("F01", lambda x: x["recovery_evidence"][0].update(service_id="ii-nope"), "recovery_evidence")
    _must_fail("F01", lambda x: x["signal_model"].update(propagate=[]), "never produced")
    _must_fail("F48", lambda x: x["signal_model"].pop("change"), "requires a signal_model.change")           # config/change family needs a REAL change
    _must_fail("F48", lambda x: x["signal_model"]["change"].update(kind="scenario_action"), "REAL change kind|enum|scenario_action")
    _must_fail("F41", lambda x: x["signal_model"]["primary"][0].update(service="ii-order-service", edge=None), "exactly one|edge")                      # network family only on edges
    def strip(x):
        sm = x["signal_model"]
        for e in sm["primary"] + [m for pr in sm.get("propagate", []) for m in pr["metrics"]] + sm.get("propagate", []):
            e.pop("persist_after_recovery", None); e.pop("regress_after_s", None)
    _must_fail("F50", strip, "persisting or regressing")


def test_a_run_for_an_unknown_metric_or_edge_cannot_be_compiled():
    sm = {"primary": [{"edge": ["ii-order-service", "ii-redis"], "metric": "network_latency_ms", "to": 100}]}
    with pytest.raises(ModelError, match="not an edge"):
        compile_effects(sm, {}, WORLD)
    with pytest.raises(ModelError, match="not an edge metric"):
        compile_effects({"primary": [{"edge": ["ii-order-service", "ii-postgres"], "metric": "request_latency_ms", "to": 100}]}, {}, WORLD)
    with pytest.raises(ModelError, match="unknown parameter"):
        compile_effects({"primary": [{"service": "ii-postgres", "metric": "connection_count", "to": "$nope"}]}, {}, WORLD)


# ================================================================ the simulator
def test_simulation_is_deterministic_and_seed_sensitive():
    s = SC["F01"]
    a, b, c = build_plan(s, {}), build_plan(s, {}), build_plan(s, {"seed": 7})
    from ii_scenarios.runner import SimFeed
    fa, fb, fc = SimFeed(a, T0), SimFeed(b, T0), SimFeed(c, T0)
    assert all(fa.samples(i) == fb.samples(i) for i in (0, 5, 30, 40))                                  # same request => identical telemetry
    assert any(fa.samples(i) != fc.samples(i) for i in (0, 5, 30, 40))                                  # another seed => other noise
    assert a.seed == "F01|0" and c.seed == "F01|7"


def test_the_healthy_world_never_trips_the_detector_by_chance():
    for sid in ("F01", "F21", "F46"):
        plan = replace(build_plan(SC[sid], {}), effects=[])                                          # same series, NO fault
        sim = Sim(plan, T0, id_salt="healthy")
        for _ in range(plan.n_detect):
            sim.step()
        assert sim.anomalies == [], (sid, [(a.service_id, a.metric) for a in sim.anomalies][:5])


def test_anomaly_ids_are_namespaced_per_run_but_stable_within_one():
    plan = build_plan(SC["F01"], {})
    def first_ids(salt):
        sim = Sim(plan, T0, id_salt=salt)
        for _ in range(plan.n_detect): sim.step()
        return [a.anomaly_id for a in sim.anomalies]
    a1, a2, b = first_ids("run-a"), first_ids("run-a"), first_ids("run-b")
    assert a1 == a2 and a1 and set(a1).isdisjoint(b)


# ================================================================ ground truth is never a signal
@pytest.mark.parametrize("sid", ["F01", "F21", "F31", "F41"])
def test_swapping_the_ground_truth_changes_nothing_the_engines_produce(sid):
    run_id = "00000000-0000-4000-8000-0000000000a1"
    def go(scn):
        evs = []
        def emit(e):
            evs.append(e); return "11111111-1111-4111-8111-111111111111"
        out, _ = run_detection(build_plan(scn, {}), run_id, NOW, emit)
        return out, evs
    real = SC[sid]
    wrong = copy.deepcopy(real.d); wrong["ground_truth"]["root_cause"] = "ii-frontend" if real.d["ground_truth"]["root_cause"] != "ii-frontend" else "ii-postgres"
    o1, e1 = go(real); o2, e2 = go(Scenario(wrong))
    assert o1.rca == o2.rca and o1.impact == o2.impact and o1.correlation == o2.correlation
    non_truth = lambda evs: [e for e in evs if not (e["event_type"] == "EVIDENCE_ADDED" and e["payload"].get("evidence_type") == "scenario_ground_truth")]
    assert non_truth(e1) == non_truth(e2)                                                              # every other event is byte-identical
    assert any(e["payload"].get("evidence_type") == "scenario_ground_truth" for e in e1 if e["event_type"] == "EVIDENCE_ADDED")      # the label is attached (for display/evaluation)...
    assert o1.rca["primary_suspect"] != wrong["ground_truth"]["root_cause"] or o1.rca["primary_suspect"] == real.d["ground_truth"]["root_cause"]   # ...and not copied into the verdict


# ================================================================ the recovery verifier
@pytest.mark.parametrize("sid,state", [("F01", "VERIFIED"), ("F41", "VERIFIED"), ("F44", "VERIFIED"), ("F12", "VERIFIED"), ("F15", "REGRESSED"), ("F26", "NOT_RECOVERED"), ("F50", "NOT_RECOVERED")])
def test_recovery_is_verified_from_observed_telemetry_and_partial_recovery_never_passes(sid, state):
    plan = build_plan(SC[sid], {})
    v = run_recovery(plan, "run-x", T0)
    assert v.state == state, [o for o in v.observations if not o["ok"]]
    assert v.verified == (state == "VERIFIED")
    assert (SC[sid].rules["expected_verification"] == "verified") == v.verified
    if state != "VERIFIED":
        assert any(not o["ok"] for o in v.observations)                                              # a failing observation backs every non-verified verdict


def test_a_flapping_fault_that_ends_with_mitigation_is_not_called_a_regression():
    v = run_recovery(build_plan(SC["F12"], {}), "run-x", T0)
    assert v.verified and v.regressed == []


def test_a_fault_that_returns_after_mitigation_is_reported_as_regressed_even_if_it_also_never_settled():
    v = run_recovery(build_plan(SC["F15"], {}), "run-x", T0)
    assert v.state == "REGRESSED" and "ii-product-service:request_latency_ms" in v.regressed


def test_edge_metric_recovery_criteria_check_every_observed_peer_series():
    v = run_recovery(build_plan(SC["F41"], {}), "run-x", T0)
    crit = [o for o in v.observations if o["check"] == "criterion"]
    assert any("[peer=ii-postgres]" in o["subject"] for o in crit) and all(o["ok"] for o in crit)


# ================================================================ the judge (pure)
def outcome(**kw):
    base = dict(fault_start="2026-10-20T10:10:00Z", t_end="2026-10-20T10:20:00Z", first_anomaly={"ii-postgres:x": "2026-10-20T10:10:30Z"}, incident_ids={"c": "i1"}, raw_alerts=10,
                baseline_false_positives=0, topology_stale=False, correlation={"alert_count_raw": 10, "alert_count_grouped": 1},
                rca={"primary_suspect": "ii-postgres", "confidence_state": "PLAUSIBLE", "hypotheses": [{"entity_id": "ii-postgres"}, {"entity_id": "ii-order-service"}]},
                impact={"priority": "HIGH", "affected_services": ["ii-postgres", "ii-order-service"], "observed_impact": [{"x": 1}]})
    base.update(kw)
    return SimpleNamespace(**base)


VER = lambda ok, state="VERIFIED": SimpleNamespace(verified=ok, state=state)


def test_judge_pass_needs_recovery_and_is_partial_without_it():
    s = SC["F01"]
    assert J.judge(s, outcome(), None)["verdict"] == "PARTIAL"
    assert J.judge(s, outcome(), VER(True))["verdict"] == "PASS"


def test_judge_distinguishes_wrong_from_abstained_and_never_counts_abstaining_as_correct():
    s = SC["F01"]
    wrong = J.judge(s, outcome(rca={"primary_suspect": "ii-frontend", "confidence_state": "PLAUSIBLE", "hypotheses": [{"entity_id": "ii-frontend"}, {"entity_id": "ii-postgres"}]}), VER(True))
    abst = J.judge(s, outcome(rca={"primary_suspect": None, "confidence_state": "UNCERTAIN", "hypotheses": [{"entity_id": "ii-postgres"}]}), VER(True))
    assert wrong["metrics"]["rca_outcome"] == "WRONG" and wrong["metrics"]["rca_true_cause_rank"] == 2 and wrong["verdict"] != "PASS"
    assert abst["metrics"]["rca_outcome"] == "ABSTAINED" and abst["metrics"]["rca_correct"] is False and abst["verdict"] != "PASS"
    ok_abst = J.judge(SC["F19"], outcome(rca={"primary_suspect": None, "confidence_state": "UNCERTAIN", "hypotheses": []}), VER(True))
    assert [c for c in ok_abst["checks"] if c["check"] == "rca"][0]["ok"] is True                    # only where the scenario explicitly allows an uncertain RCA


def test_judge_checks_state_not_just_suspect():
    r = J.judge(SC["F01"], outcome(rca={"primary_suspect": "ii-postgres", "confidence_state": "UNCERTAIN", "hypotheses": [{"entity_id": "ii-postgres"}]}), VER(True))
    assert [c for c in r["checks"] if c["check"] == "rca"][0]["ok"] is False and "state not in" in r["notes"]


@pytest.mark.parametrize("kw,check", [
    (dict(raw_alerts=1), "detected"), (dict(first_anomaly={"a:b": "2026-10-20T10:50:00Z"}), "detected"), (dict(baseline_false_positives=2, raw_alerts=12), "no_false_positives"),
    (dict(incident_ids={"a": "i1", "b": "i2"}), "incident_count"), (dict(incident_ids={}), "incident_count"),
    (dict(correlation={"alert_count_raw": 10, "alert_count_grouped": 9}), "alert_compression"), (dict(impact={"priority": "HIGH", "affected_services": ["x"], "observed_impact": []}), "impact")])
def test_judge_each_check_can_fail_on_its_own(kw, check):
    r = J.judge(SC["F01"], outcome(**kw), VER(True))
    assert [c for c in r["checks"] if c["check"] == check][0]["ok"] is False and r["verdict"] != "PASS"


def test_judge_priority_is_measured_but_does_not_decide_the_verdict():
    r = J.judge(SC["F01"], outcome(impact={"priority": "LOW", "affected_services": ["ii-postgres"], "observed_impact": [{"x": 1}]}), VER(True))
    assert r["verdict"] == "PASS" and r["metrics"]["priority_match"] is False and r["metrics"]["expected_priority"] == "HIGH"


def test_judge_a_scenario_that_must_not_verify_passes_only_when_recovery_is_not_verified():
    s = SC["F50"]
    assert J.judge(s, outcome(correlation={"alert_count_raw": 10, "alert_count_grouped": 1}, rca={"primary_suspect": "ii-inventory-service", "confidence_state": "PLAUSIBLE", "hypotheses": [{"entity_id": "ii-inventory-service"}]}), VER(False, "NOT_RECOVERED"))["verdict"] == "PASS"
    falsely = J.judge(s, outcome(rca={"primary_suspect": "ii-inventory-service", "confidence_state": "PLAUSIBLE", "hypotheses": [{"entity_id": "ii-inventory-service"}]}), VER(True))
    assert falsely["verdict"] != "PASS" and "NOT to be verified" in falsely["notes"]            # a false 'recovered' is a failed scenario
