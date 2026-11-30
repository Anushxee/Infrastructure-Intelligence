"""Z-score detector with direction, absolute-deviation guard and consecutive-sample confirmation.

A point BREACHES when ALL hold:
  1. it deviates in the metric's bad direction (registry detector.bad_direction: up | down | both)
  2. |value - mean| >= registry detector.min_abs_deviation       (guards the zero/low-variance case)
  3. |z| >= z_threshold, z = (value - mean) / effective_std       (effective_std never 0)
An anomaly needs `breach_confirmations` consecutive breaching points at the END of the evaluation window,
which suppresses single-sample noise at the cost of (confirmations-1) sample intervals of latency.
"""
from __future__ import annotations
import math
import uuid

from ..telemetry.models import Metric, load_registry
from .base import Anomaly, Baseline, DetectionResult, load_config
from .baseline import compute_baseline

ANOMALY_NS = uuid.UUID("5e8d4f10-92c3-4a76-b1a0-7f3e2d9c4b33")
SEV = ("low", "medium", "high", "critical")


class ZScoreDetector:
    name = "zscore"

    def __init__(self, config: dict | None = None, registry: dict | None = None):
        self.cfg = config or load_config()
        self.reg = (registry or load_registry())["metrics"]
        self.version = self.cfg["detector_version"]

    # -- helpers ---------------------------------------------------------------------------------
    def _hints(self, metric: str) -> tuple[str, float]:
        d = self.reg.get(metric, {}).get("detector", {})
        return d.get("bad_direction", "both"), float(d.get("min_abs_deviation", 0.0))

    def severity(self, z: float) -> str:
        a, b = abs(z), self.cfg["severity_bands"]
        return SEV[3] if a >= b["critical"] else SEV[2] if a >= b["high"] else SEV[1] if a >= b["medium"] else SEV[0]

    def confidence(self, z: float, baseline: Baseline) -> float:
        """Heuristic, NOT calibrated (calibration is a Stage 20 evaluation task):
        magnitude term 0.5 at threshold -> ~1 for large |z|, scaled down when the baseline is thin."""
        magnitude = 1 - 0.5 * math.exp(-(abs(z) - self.cfg["z_threshold"]) / 2)
        sample_factor = min(1.0, baseline.sample_count / (3 * self.cfg["min_samples"]))
        return round(min(0.99, magnitude * (0.5 + 0.5 * sample_factor)), 2)

    def zscore(self, value: float, b: Baseline) -> float:
        return (value - b.mean) / b.effective_std

    def breaches(self, p: Metric, b: Baseline) -> bool:
        direction, min_abs = self._hints(p.metric)
        dev = p.value - b.mean
        if direction == "up" and dev <= 0 or direction == "down" and dev >= 0:
            return False
        return abs(dev) >= min_abs and abs(self.zscore(p.value, b)) >= self.cfg["z_threshold"]

    # -- Detector.evaluate -----------------------------------------------------------------------
    def evaluate(self, reference, window, now, *, frozen: Baseline | None = None, window_start: str | None = None,
                 series_key: tuple = ()) -> DetectionResult:
        window = sorted(window, key=lambda p: (p.timestamp, p.metric_id))
        if not window:
            return DetectionResult("NO_DATA", series_key, frozen, None, "no samples in the evaluation window (missing, not normal)")
        if frozen is not None:
            b = frozen                                   # active episode: baseline stays frozen
        elif reference:
            b = compute_baseline(reference, min(p.timestamp for p in reference), max(p.timestamp for p in reference), min_samples=self.cfg["min_samples"],
                                 epsilon_rel=self.cfg["epsilon_rel"], epsilon_abs=self.cfg["epsilon_abs"])
        else:
            b = None
        if b is None:
            return DetectionResult("INSUFFICIENT_BASELINE", series_key, None, None,
                                   f"{len(reference)} baseline samples < minimum {self.cfg['min_samples']}")
        k = self.cfg["breach_confirmations"]
        tail = window[-k:]
        if len(window) >= k and all(self.breaches(p, b) for p in tail):
            return DetectionResult("ANOMALY", series_key, b, self._anomaly(window, tail, b, now, window_start, series_key), "confirmed breach")
        return DetectionResult("NORMAL", series_key, b, None, "within baseline")

    def clear_check(self, window: list[Metric], b: Baseline) -> bool:
        """True when the last `clear_confirmations` points are all non-breaching (episode may close)."""
        c = self.cfg["clear_confirmations"]
        window = sorted(window, key=lambda p: (p.timestamp, p.metric_id))
        return len(window) >= c and not any(self.breaches(p, b) for p in window[-c:])

    def _anomaly(self, window, tail, b, now, window_start, series_key) -> Anomaly:
        last = window[-1]
        z = self.zscore(last.value, b)
        direction = "above" if z > 0 else "below"
        floor_note = " (std floored by epsilon)" if b.floored else ""
        reason = (f"{last.metric} {last.value:g} {last.unit} is {abs(z):.1f} standard deviations {direction} the rolling mean "
                  f"{b.mean:g} (n={b.sample_count}, std={b.std:g}, effective_std={b.effective_std:g}{floor_note}); "
                  f"the last {len(tail)} consecutive samples all breached z>={self.cfg['z_threshold']:g}")
        # id_salt (default "": ids are unchanged) namespaces anomalies per scenario RUN: two independent simulated runs that observe the same series in the
        # same tick are different universes and must not collide on one deterministic id. Real telemetry never sets it, so real dedup is unchanged.
        salt = self.cfg.get("id_salt") or ""
        aid = str(uuid.uuid5(ANOMALY_NS, f"{self.version}|{series_key}|{window[0].timestamp}" + (f"|run:{salt}" if salt else "")))
        return Anomaly(aid, last.service_id, last.metric, last.value, round(b.mean, 6), round(z, 3), self.name, self.version,
                       self.severity(z), self.confidence(z, b), window_start or window[0].timestamp, now, reason,
                       tuple(p.metric_id for p in tail), last.provenance, b, dict(last.labels))
