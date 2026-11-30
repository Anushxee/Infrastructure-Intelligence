"""Detector interface + result types. Detectors are pure: (series points, config, now) -> DetectionResult."""
from __future__ import annotations
import json
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Protocol

from ..telemetry.models import Metric


@lru_cache(maxsize=None)
def _cfg(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_config(path=None) -> dict:
    from ..contracts import shared_dir
    return dict(_cfg(str(path or shared_dir() / "constants" / "anomaly.json")))


@dataclass(frozen=True)
class Baseline:
    mean: float
    std: float                 # sample standard deviation (n-1); 0.0 for a constant series
    effective_std: float       # std after the epsilon floor - the value actually divided by
    sample_count: int
    window_start: str
    window_end: str
    floored: bool              # True when effective_std came from the epsilon floor

    def to_dict(self) -> dict:
        return {"mean": self.mean, "std": self.std, "effective_std": self.effective_std, "sample_count": self.sample_count,
                "window_start": self.window_start, "window_end": self.window_end}


@dataclass(frozen=True)
class Anomaly:
    anomaly_id: str
    service_id: str
    metric: str
    observed_value: float
    expected_value: float
    deviation: float           # signed z-score
    detector: str
    detector_version: str
    severity: str              # low | medium | high | critical
    confidence: float
    window_start: str
    window_end: str
    reason: str
    evidence_refs: tuple[str, ...]
    provenance: str            # observed | simulated
    baseline: Baseline
    labels: dict = field(default_factory=dict, compare=False)

    def to_payload(self) -> dict:
        """ANOMALY_DETECTED payload (shared/contracts/events/anomaly_detected.schema.json)."""
        return {"anomaly_id": self.anomaly_id, "service_id": self.service_id, "metric": self.metric,
                "observed_value": self.observed_value, "expected_value": self.expected_value, "deviation": self.deviation,
                "detector": self.detector, "severity": self.severity, "confidence": self.confidence,
                "window_start": self.window_start, "window_end": self.window_end, "reason": self.reason,
                "evidence_refs": list(self.evidence_refs), "provenance": self.provenance,
                "detector_version": self.detector_version, "baseline": self.baseline.to_dict()}


# Statuses: NORMAL | ANOMALY (new episode) | ONGOING (episode continues, no new event) | RECOVERED (episode closed)
#           INSUFFICIENT_BASELINE | NO_DATA   <- missing data is reported, never silently treated as normal
@dataclass(frozen=True)
class DetectionResult:
    status: str
    series_key: tuple
    baseline: Baseline | None = None
    anomaly: Anomaly | None = None
    detail: str = ""


class Detector(Protocol):
    name: str
    version: str

    def evaluate(self, reference: list[Metric], window: list[Metric], now: str, *, frozen: Baseline | None = None) -> DetectionResult: ...
