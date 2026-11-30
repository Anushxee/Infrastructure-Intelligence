"""Compile a scenario's declarative signal_model + bounded parameters into concrete Effects (pure, deterministic).

signal_model = {
  "primary":   [ {service|edge, metric, shape, to|mult|add, delay_s, ramp_s, width_s, period_s, duty, persist_after_recovery, regress_after_s} ],
  "propagate": [ {from, direction, max_hops, metrics:[{metric,to|mult|add,...}], delay_s_per_hop, attenuation, exclude, only_kinds, persist_after_recovery} ],
  "change":    {kind, service, lead_s, actor, details}         # an OBSERVED deployment/config change that precedes the fault (change correlation evidence)
  "topology":  {stale_age_s}                                   # the topology knowledge is that old when the fault happens
}
Numbers may be literals, "$param", or {"param": name, "scale": a, "offset": b}. Nothing here knows about scenario ids."""
from __future__ import annotations
from dataclasses import dataclass

from ii_intel.telemetry.models import load_registry
from .world import EDGE_METRICS, World

SHAPES = ("step", "ramp", "spike", "intermittent")
VALUE_KEYS = ("to", "mult", "add")


class ModelError(ValueError):
    pass


@dataclass(frozen=True)
class Effect:
    service: str
    metric: str
    labels: tuple                      # sorted (key, value) pairs, e.g. (("peer", "ii-postgres"),)
    shape: str
    mode: str                          # to | mult | add (already attenuated for propagated effects)
    amount: float
    start_s: float                     # seconds after fault start
    ramp_s: float = 0.0
    width_s: float = 0.0
    period_s: float = 0.0
    duty: float = 0.5
    persist: bool = False              # survives recovery (partial recovery)
    regress_after_s: float | None = None   # returns this long after recovery (regression)
    origin: str = "primary"
    hop: int = 0

    @property
    def series(self) -> tuple:
        return (self.service, self.metric, self.labels)


def num(v, params: dict, where: str = "value") -> float:
    if isinstance(v, bool):
        raise ModelError(f"{where}: booleans are not numbers")
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str) and v.startswith("$"):
        if v[1:] not in params:
            raise ModelError(f"{where}: unknown parameter {v}")
        return num(params[v[1:]], {}, where)
    if isinstance(v, dict) and set(v) <= {"param", "scale", "offset"} and "param" in v:
        if v["param"] not in params:
            raise ModelError(f"{where}: unknown parameter {v['param']}")
        return num(params[v["param"]], {}, where) * float(v.get("scale", 1)) + float(v.get("offset", 0))
    raise ModelError(f"{where}: cannot read a number from {v!r}")


def sid(v, params: dict, where: str = "service") -> str:
    if isinstance(v, str) and v.startswith("$"):
        if v[1:] not in params:
            raise ModelError(f"{where}: unknown parameter {v}")
        return str(params[v[1:]])
    if isinstance(v, str):
        return v
    raise ModelError(f"{where}: expected a service id, got {v!r}")


def _value(spec: dict, params: dict, where: str) -> tuple[str, float]:
    keys = [k for k in VALUE_KEYS if k in spec]
    if len(keys) != 1:
        raise ModelError(f"{where}: exactly one of {VALUE_KEYS} is required, got {keys}")
    return keys[0], num(spec[keys[0]], params, f"{where}.{keys[0]}")


def _check_metric(world: World, service: str, metric: str, edge: bool, where: str) -> tuple[float, float]:
    reg = load_registry()["metrics"]
    if metric not in reg:
        raise ModelError(f"{where}: metric {metric!r} is not in the metric registry")
    if service not in world.services:
        raise ModelError(f"{where}: unknown service {service!r}")
    b = world.baseline(service, metric, edge=edge)
    if b is None:
        raise ModelError(f"{where}: no healthy baseline is declared for {metric} on {service} (world.json)")
    return b


def _shape_args(spec: dict, params: dict, where: str) -> dict:
    shape = spec.get("shape", "step")
    if shape not in SHAPES:
        raise ModelError(f"{where}: unknown shape {shape!r}")
    out = {"shape": shape, "start_s": num(spec.get("delay_s", 0), params, where + ".delay_s"), "ramp_s": num(spec.get("ramp_s", 0), params, where + ".ramp_s"),
           "width_s": num(spec.get("width_s", 0), params, where + ".width_s"), "period_s": num(spec.get("period_s", 0), params, where + ".period_s"),
           "duty": num(spec.get("duty", 0.5), params, where + ".duty")}
    if out["start_s"] < 0:
        raise ModelError(f"{where}: delay_s must be >= 0")
    if shape == "ramp" and out["ramp_s"] <= 0:
        raise ModelError(f"{where}: a ramp needs ramp_s > 0")
    if shape == "spike" and out["width_s"] <= 0:
        raise ModelError(f"{where}: a spike needs width_s > 0")
    if shape == "intermittent" and (out["period_s"] <= 0 or not 0 < out["duty"] < 1):
        raise ModelError(f"{where}: intermittent needs period_s > 0 and 0 < duty < 1")
    return out


def _attenuate(mode: str, amount: float, mean: float, factor: float) -> float:
    if mode == "to":
        return mean + (amount - mean) * factor
    if mode == "mult":
        return 1 + (amount - 1) * factor
    return amount * factor


def compile_effects(signal_model: dict, params: dict, world: World) -> list[Effect]:
    out: list[Effect] = []
    prim_services: list[str] = []
    for i, p in enumerate(signal_model.get("primary", [])):
        w = f"primary[{i}]"
        if ("service" in p) == ("edge" in p):
            raise ModelError(f"{w}: exactly one of service / edge")
        metric = p["metric"]
        if "edge" in p:
            src, dst = sid(p["edge"][0], params, w), sid(p["edge"][1], params, w)
            if not world.has_edge(src, dst):
                raise ModelError(f"{w}: {src}->{dst} is not an edge of the world")
            if metric not in EDGE_METRICS:
                raise ModelError(f"{w}: {metric} is not an edge metric {EDGE_METRICS}")
            service, labels, edge = src, (("peer", dst),), True
        else:
            service, labels, edge = sid(p["service"], params, w), (), False
        mean, _ = _check_metric(world, service, metric, edge, w)
        mode, amount = _value(p, params, w)
        prim_services.append(service)
        out.append(Effect(service, metric, labels, mode=mode, amount=amount, persist=bool(p.get("persist_after_recovery")),
                          regress_after_s=None if p.get("regress_after_s") is None else num(p["regress_after_s"], params, w + ".regress_after_s"),
                          **_shape_args(p, params, w)))
    for i, pr in enumerate(signal_model.get("propagate", [])):
        w = f"propagate[{i}]"
        direction = pr.get("direction", "dependents")
        if direction not in ("dependents", "dependencies", "explicit"):
            raise ModelError(f"{w}: direction must be dependents|dependencies|explicit")
        att = num(pr.get("attenuation", 0.7), params, w + ".attenuation")
        if not 0 < att <= 1:
            raise ModelError(f"{w}: attenuation must be in (0, 1]")
        per_hop = num(pr.get("delay_s_per_hop", 15), params, w + ".delay_s_per_hop")
        best: dict[str, int] = {}
        if direction == "explicit":
            # secondary effects that do not follow dependency direction (e.g. cache-fallback load landing on the database)
            for t in pr.get("targets", []):
                best[sid(t["service"], params, w)] = int(t.get("hop", 1))
            if not best:
                raise ModelError(f"{w}: explicit propagation needs targets")
        else:
            origins = [sid(pr["from"], params, w)] if "from" in pr else list(dict.fromkeys(prim_services))
            if not origins:
                raise ModelError(f"{w}: no origin service")
            excl, kinds = set(pr.get("exclude", [])), set(pr.get("only_kinds", []))
            for o in origins:
                for s, h in world.reach(o, direction, int(num(pr.get("max_hops", 2), params, w + ".max_hops"))).items():
                    if s in origins or s in excl or (kinds and world.kind(s) not in kinds):
                        continue
                    best[s] = min(best.get(s, 99), h)
        for s, h in sorted(best.items()):
            for j, m in enumerate(pr["metrics"]):
                ww = f"{w}.metrics[{j}]"
                mean, _ = _check_metric(world, s, m["metric"], False, ww)
                mode, amount = _value(m, params, ww)
                f = att ** max(0, h - 1)
                args = _shape_args({**m, "delay_s": num(m.get("delay_s", 0), params, ww) + num(pr.get("delay_s", 0), params, w) + per_hop * h}, params, ww)
                out.append(Effect(s, m["metric"], (), mode=mode, amount=_attenuate(mode, amount, mean, f), origin="propagated", hop=h,
                                  persist=bool(m.get("persist_after_recovery", pr.get("persist_after_recovery"))), **args))
    return out


def change_spec(signal_model: dict, params: dict, world: World) -> dict | None:
    c = signal_model.get("change")
    if not c:
        return None
    service = sid(c["service"], params, "change.service")
    if service not in world.services:
        raise ModelError(f"change.service: unknown service {service!r}")
    if c["kind"] not in ("deployment", "config", "feature_flag", "restart"):
        raise ModelError("change.kind must be a REAL change kind (deployment|config|feature_flag|restart); scenario_action is ground truth and is never a signal")
    return {"kind": c["kind"], "service": service, "lead_s": num(c.get("lead_s", 120), params, "change.lead_s"), "actor": c.get("actor", "deploy-bot"), "details": dict(c.get("details", {}))}


def topology_spec(signal_model: dict, params: dict) -> dict:
    t = signal_model.get("topology") or {}
    return {"stale_age_s": num(t.get("stale_age_s", 0), params, "topology.stale_age_s")}


def monitored_series(effects: list[Effect], world: World) -> list[tuple]:
    """Every series that gets a healthy baseline: each service's core metrics + every series an effect touches."""
    keys: dict[tuple, bool] = {}
    for sid_ in world.services:
        for m in world.core_metrics(sid_):
            if world.baseline(sid_, m) is not None:
                keys[(sid_, m, ())] = True
    for e in effects:
        keys[e.series] = True
    return sorted(keys)
