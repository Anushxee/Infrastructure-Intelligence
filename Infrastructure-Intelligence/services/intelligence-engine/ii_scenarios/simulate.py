"""Deterministic telemetry for the scenario world. Pure function of (effects, seed, time): the same inputs give byte-identical samples, which is
what lets a run's recovery be re-derived after an API restart. Healthy noise is bounded (clipped) by construction so the healthy baseline can
never trip the detector by chance; the detector is NOT told anything about the scenario."""
from __future__ import annotations
import hashlib
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from ii_intel.telemetry.models import load_registry
from .model import Effect
from .world import World


def _u(key: str) -> float:
    return (int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big") + 1) / (2 ** 64 + 2)


def noise(seed: str, series: str, i: int, clip: float) -> float:
    """Deterministic ~N(0,1), clipped to +-clip sigma (Box-Muller over a hash)."""
    z = math.sqrt(-2.0 * math.log(_u(f"{seed}|{series}|{i}|a"))) * math.cos(2 * math.pi * _u(f"{seed}|{series}|{i}|b"))
    return max(-clip, min(clip, z))


@dataclass(frozen=True)
class Recovery:
    at_s: float                # seconds after fault start when mitigation is applied
    decay_s: float = 30.0      # how quickly a recovered effect fades


def envelope(e: Effect, t: float, rec: Recovery | None) -> float:
    """0..1 strength of effect e at fault-relative time t."""
    d = t - e.start_s
    if d < 0:
        return 0.0
    if e.shape == "step":
        v = 1.0
    elif e.shape == "ramp":
        v = min(1.0, d / e.ramp_s)
    elif e.shape == "spike":
        v = 1.0 if d < e.width_s else 0.0
    else:                                                    # intermittent (flapping)
        v = 1.0 if (d % e.period_s) < e.duty * e.period_s else 0.0
    if rec is not None and not e.persist and t >= rec.at_s:
        if e.regress_after_s is not None and t >= rec.at_s + e.regress_after_s:
            return v                                         # the fault is BACK
        if e.shape == "intermittent":
            return 0.0                                       # a flapping fault fires or it does not: mitigation ends the pulse train, it does not leave shrinking pulses behind
        v *= max(0.0, 1.0 - (t - rec.at_s) / rec.decay_s)
    return v


def _clip(world: World, metric: str, v: float) -> float:
    r = load_registry()["metrics"][metric]
    lo, hi = r.get("min"), r.get("max")
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return v


def sample_value(world: World, series: tuple, effects_by_series: dict, seed: str, i: int, t: float, rec: Recovery | None) -> float:
    service, metric, labels = series
    mean, rel = world.baseline(service, metric, edge=bool(labels))
    v = mean * (1 + rel * noise(seed, f"{service}|{metric}|{labels}", i, world.d["noise_clip_sigma"])) if mean else 0.0
    for e in effects_by_series.get(series, ()):
        k = envelope(e, t, rec)
        if k <= 0:
            continue
        delta = (e.amount - mean) if e.mode == "to" else (mean * (e.amount - 1) if e.mode == "mult" else e.amount)
        v += k * delta
    return _clip(world, metric, v)


def group(effects: list[Effect]) -> dict:
    out: dict = {}
    for e in effects:
        out.setdefault(e.series, []).append(e)
    return out


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def samples_for_tick(world: World, series_keys: list[tuple], effects_by_series: dict, seed: str, i: int, t0: datetime, fault_start_tick: int,
                     rec: Recovery | None, source: str = "simulation") -> list[dict]:
    ts = t0 + timedelta(seconds=world.tick_s * i)
    t = (i - fault_start_tick) * world.tick_s
    return [{"service_id": s, "metric": m, "value": round(sample_value(world, (s, m, lab), effects_by_series, seed, i, t, rec), 6), "timestamp": iso(ts),
             "labels": dict(lab) if lab else {"route": "*"}, "source": source}
            for (s, m, lab) in series_keys]
