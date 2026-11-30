"""Scenario contracts: load scenarios/definitions/*.json + registry.json, validate against the shared schema AND semantically.
A definition that is internally inconsistent (target of the wrong kind, signal that the model never produces, unknown metric, ground truth that
is not a service, priority/target mismatch, parameter outside its bounds ...) fails at load time, not mid-incident."""
from __future__ import annotations
import json
import re
from dataclasses import dataclass
from functools import lru_cache

from ii_shared import contracts
from .families import FAMILIES, MAX_RUN_SECONDS, RISK_ORDER, family_of
from .model import ModelError, change_spec, compile_effects, monitored_series
from .paths import scenarios_dir
from .world import World

RESPONSE_TARGET = {"HIGH": 10, "MEDIUM": 30, "LOW": 120}
CATEGORIES = ("database", "api", "redis_queue", "business", "network_resource_distributed")
EVAL_RULE_KEYS = {"acceptable_root_causes", "expected_rca_states", "min_detect", "max_detection_latency_s", "expect_stale_topology", "expected_verification",
                  "max_incidents", "min_alert_compression", "ground_truth_note", "allow_uncertain_rca"}
DEFAULT_DURATION_S = 300
SEED_MAX = 9999


class ScenarioError(ValueError):
    pass


class ParameterError(ScenarioError):
    pass


@dataclass(frozen=True)
class Scenario:
    d: dict

    @property
    def id(self) -> str: return self.d["scenario_id"]
    @property
    def family(self): return family_of(self.d["injector_type"])
    @property
    def rules(self) -> dict: return self.d.get("evaluation_rules", {})

    def defaults(self) -> dict:
        return dict(self.d["parameters"])

    def validate_parameters(self, requested: dict | None) -> dict:
        """Merge a run request's overrides over the defaults. Only bounded numeric tunables may be overridden; everything is range-checked."""
        requested = requested or {}
        if not isinstance(requested, dict):
            raise ParameterError("parameters must be an object")
        bounds = self.d.get("parameter_bounds", {})
        out = self.defaults()
        out.setdefault("seed", 0)                    # built-in tunable: the deterministic noise seed (same scenario + params + seed => byte-identical telemetry)
        for k, v in requested.items():
            if k == "seed":
                if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= SEED_MAX:
                    raise ParameterError(f"parameter 'seed' must be an integer in [0, {SEED_MAX}]")
                out[k] = v
                continue
            if k not in bounds:
                raise ParameterError(f"parameter {k!r} is not tunable for {self.id}; tunable: {sorted(bounds) + ['seed']}")
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ParameterError(f"parameter {k!r} must be a number")
            lo, hi = bounds[k]["min"], bounds[k]["max"]
            if not lo <= v <= hi:
                raise ParameterError(f"parameter {k!r}={v} is outside its bounds [{lo}, {hi}]")
            out[k] = v
        return out

    def duration_s(self, params: dict) -> float:
        return float(params.get("duration_s", DEFAULT_DURATION_S))


def _load_defs() -> list[dict]:
    out = []
    for f in sorted((scenarios_dir() / "definitions").glob("*.json")):
        data = json.loads(f.read_text(encoding="utf-8"))
        out.extend(data["scenarios"])
    return out


def _check(d: dict, world: World) -> None:
    sid = d["scenario_id"]
    bad = lambda m: ScenarioError(f"{sid}: {m}")   # noqa: E731
    contracts.validate("scenarios/scenario.schema.json", {k: v for k, v in d.items()})
    if not re.fullmatch(r"F[0-9]{2}", sid):
        raise bad("canonical id must be the letter F followed by two digits")
    if d["category"] not in CATEGORIES:
        raise bad(f"category must be one of {CATEGORIES}")
    fam = family_of(d["injector_type"])
    if RISK_ORDER.index(d["risk_level"]) > RISK_ORDER.index(fam.risk_ceiling):
        raise bad(f"risk_level {d['risk_level']} exceeds the {fam.name} family ceiling {fam.risk_ceiling}")
    for need in ("signal_model", "parameter_bounds", "supported_modes", "expected_signal_chain", "expected_impact", "response_target_minutes", "recovery_evidence",
                 "expected_affected_services", "expected_priority", "developer_focus", "evaluation_rules", "challenge", "classification"):
        if need not in d:
            raise bad(f"missing {need}")
    if d["execution_mode"] not in d["supported_modes"]:
        raise bad("execution_mode must be one of supported_modes")
    if d["supported_modes"] != ["simulated"] or d["execution_mode"] != "simulated":
        raise bad("this build has no physical injector: supported_modes and execution_mode must be ['simulated'] (never claim physical validation)")
    if RESPONSE_TARGET[d["expected_priority"]] != d["response_target_minutes"]:
        raise bad("response_target_minutes does not match expected_priority (HIGH 10 / MEDIUM 30 / LOW 120)")
    bounds = d["parameter_bounds"]
    for k, b in bounds.items():
        if k not in d["parameters"]:
            raise bad(f"bound for unknown parameter {k}")
        if not b["min"] <= d["parameters"][k] <= b["max"]:
            raise bad(f"default {k}={d['parameters'][k]} is outside its own bounds")
    if "duration_s" in bounds and bounds["duration_s"]["max"] > fam.max_duration_s:
        raise bad(f"duration_s may not exceed the {fam.name} family ceiling {fam.max_duration_s}s")
    if "severity" in d["parameters"] and not 0 < d["parameters"]["severity"] <= 1:
        raise bad("severity must be in (0, 1]")
    try:
        effects = compile_effects(d["signal_model"], d["parameters"], world)
        chg = change_spec(d["signal_model"], d["parameters"], world)
    except ModelError as e:
        raise bad(f"signal_model: {e}")
    if not effects:
        raise bad("signal_model produces no effects")
    prim = [e for e in effects if e.origin == "primary"]
    derived = "nimbus-real" if all(not world.is_simulated(e.service) for e in prim) else "simulated"
    if d["classification"] != derived:
        raise bad(f"classification is {d['classification']!r} but the primary faults land on {sorted({e.service for e in prim})}: that is {derived!r} "
                  "(nimbus-real only when every faulted service is a real Nimbus service; anything touching a simulated extension service is a telemetry simulation)")
    if "change" in fam.requires and chg is None:
        raise bad(f"the {fam.name} family requires a signal_model.change")
    if "edge" in fam.requires and not all(e.labels for e in prim):
        raise bad(f"the {fam.name} family only injects on dependency edges")
    if "persist_or_regress" in fam.requires and not any(e.persist or e.regress_after_s is not None for e in effects):
        raise bad(f"the {fam.name} family requires a persisting or regressing effect")
    if "*" not in fam.target_kinds:
        for e in prim:
            if world.kind(e.service) not in fam.target_kinds:
                raise bad(f"primary effect on {e.service} ({world.kind(e.service)}) is outside the {fam.name} family targets {fam.target_kinds}")
    produced = {f"{e.service}:{e.metric}" for e in effects}
    for s in d["expected_signal_chain"] + d["expected_signals"]:
        if s not in produced:
            raise bad(f"expected signal {s!r} is never produced by the signal_model (produced: {sorted(produced)})")
    if d["expected_signal_chain"][0].split(":")[0] not in {e.service for e in prim} | {e.service for e in effects if e.start_s == min(x.start_s for x in effects)}:
        raise bad("the first expected signal must be on a service whose effect starts first")
    gt = d["ground_truth"]
    if gt["root_cause"] not in world.services:
        raise bad(f"ground_truth.root_cause {gt['root_cause']!r} is not a service of the world")
    for s in d["expected_affected_services"] + gt.get("propagation", []) + d["evaluation_rules"].get("acceptable_root_causes", []):
        if s not in world.services:
            raise bad(f"unknown service {s!r}")
    if gt["root_cause"] not in d["expected_affected_services"] and not d["evaluation_rules"].get("allow_uncertain_rca"):
        raise bad("the root cause must be among expected_affected_services")
    for r in d["recovery_evidence"]:
        if r["service_id"] not in world.services or (r["predicate"] != "within_baseline" and "value" not in r):
            raise bad(f"bad recovery_evidence {r}")
    unknown = set(d["evaluation_rules"]) - EVAL_RULE_KEYS
    if unknown:
        raise bad(f"unknown evaluation_rules {sorted(unknown)}")
    if not d["evaluation_rules"].get("expected_verification") in ("verified", "not_verified"):
        raise bad("evaluation_rules.expected_verification must be 'verified' or 'not_verified'")
    if d["recovery_required"] is not True or d["verification_required"] is not True:
        raise bad("every scenario requires recovery and verification")
    if set(d["validation"]) != {"detect", "correlate", "rca", "impact", "recover"}:
        raise bad("validation must cover detect, correlate, rca, impact and recover")
    series = monitored_series(effects, world)
    if len(series) > 160:
        raise bad(f"{len(series)} monitored series is too many for a bounded run")


@lru_cache(maxsize=None)
def _registry(path: str) -> dict:
    return json.loads(open(path, encoding="utf-8").read())


def load_all(world: World | None = None) -> dict[str, Scenario]:
    world = world or World()
    defs = _load_defs()
    ids = [d["scenario_id"] for d in defs]
    if len(ids) != len(set(ids)):
        raise ScenarioError(f"duplicate scenario ids: {sorted({i for i in ids if ids.count(i) > 1})}")
    for d in defs:
        _check(d, world)
    reg = _registry(str(scenarios_dir() / "registry.json"))
    if sorted(r["scenario_id"] for r in reg["scenarios"]) != sorted(ids):
        raise ScenarioError("registry.json does not list exactly the defined scenarios")
    byid = {r["scenario_id"]: r for r in reg["scenarios"]}
    for d in defs:
        r = byid[d["scenario_id"]]
        if (r["name"], r["category"], r["injector_type"], r["classification"]) != (d["name"], d["category"], d["injector_type"], d["classification"]):
            raise ScenarioError(f"{d['scenario_id']}: registry.json is out of sync with its definition")
    return {d["scenario_id"]: Scenario(d) for d in sorted(defs, key=lambda x: x["scenario_id"])}


def max_run_seconds() -> int:
    return MAX_RUN_SECONDS
