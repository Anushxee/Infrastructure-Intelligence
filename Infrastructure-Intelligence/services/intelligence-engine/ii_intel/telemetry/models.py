"""Canonical telemetry model + strict normalization (shared/contracts/telemetry/metric.schema.json).

Telemetry here is OBSERVED (application/infrastructure/probe), SIMULATED (scenario-driven) or DERIVED.
It is never 'predicted'; predictions are a separate concept and must not enter through this path.
"""
from __future__ import annotations
import json, math, re, uuid
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from ..topology.normalizer import NormalizationError, service_display_name, to_utc_z, load_constants

METRIC_NS = uuid.UUID("a3c1d0e2-7b44-4f0a-9e55-2b8f6d1c7a01")
_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
_SERVICE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")
SOURCES = ("application", "infrastructure", "probe", "simulation", "derived")
PROVENANCE = {"application": "observed", "infrastructure": "observed", "probe": "observed", "derived": "observed", "simulation": "simulated"}


class TelemetryRejected(ValueError):
    def __init__(self, code: str, message: str):
        self.code, self.message = code, message
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class Metric:
    metric_id: str
    service_id: str
    metric: str
    value: float
    unit: str
    timestamp: str
    labels: dict = field(default_factory=dict, compare=False)
    source: str = "application"

    @property
    def series_key(self) -> tuple:
        return (self.service_id, self.metric, tuple(sorted(self.labels.items())), self.source)

    @property
    def provenance(self) -> str:
        return PROVENANCE[self.source]

    def to_dict(self) -> dict:
        return {"metric_id": self.metric_id, "service_id": self.service_id, "metric": self.metric, "value": self.value,
                "unit": self.unit, "timestamp": self.timestamp, "labels": dict(self.labels), "source": self.source}

    @classmethod
    def from_dict(cls, d: dict) -> "Metric":
        return cls(d["metric_id"], d["service_id"], d["metric"], float(d["value"]), d["unit"], d["timestamp"], dict(d["labels"]), d["source"])


def make_metric_id(service_id: str, metric: str, labels: dict, source: str, timestamp: str) -> str:
    """Deterministic: the same observation (series + timestamp) always has the same id => duplicate detection."""
    key = f"{service_id}|{metric}|{json.dumps(sorted(labels.items()), separators=(',', ':'))}|{source}|{timestamp}"
    return str(uuid.uuid5(METRIC_NS, key))


@lru_cache(maxsize=None)
def _registry_cached(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_registry(path=None) -> dict:
    from ..contracts import shared_dir
    return _registry_cached(str(path or shared_dir() / "constants" / "metrics.json"))


class ServiceResolver:
    """Maps names seen in raw telemetry (e.g. OTel service.name 'product-service') to stable service_ids.
    With a known set (from the topology graph) unknown services are REJECTED, never invented."""

    def __init__(self, known_service_ids=None, constants: dict | None = None):
        c = constants or load_constants()
        self.known = set(known_service_ids) if known_service_ids is not None else None
        self._by_display = {}
        for sid in (self.known or ()):
            self._by_display.setdefault(service_display_name(sid, c), sid)

    def resolve(self, name) -> str | None:
        if not isinstance(name, str) or not name.strip():
            return None
        n = name.strip().lower()
        if self.known is None:
            return n if _SERVICE.match(n) else None
        return n if n in self.known else self._by_display.get(n)


def _num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise TelemetryRejected("INVALID_VALUE", f"value must be a finite number, got {v!r}")
    return float(v)


def normalize_sample(raw: dict, resolver: ServiceResolver | None = None, registry: dict | None = None) -> tuple[Metric, list[str]]:
    """raw -> (Metric, warnings). Raises TelemetryRejected(code, msg). Pure function."""
    reg = registry or load_registry()
    resolver = resolver or ServiceResolver()
    for f in ("metric", "value", "timestamp"):
        if f not in raw:
            raise TelemetryRejected("MISSING_FIELD", f"missing '{f}'")
    svc_raw = raw.get("service_id", raw.get("service"))
    if svc_raw is None:
        raise TelemetryRejected("MISSING_FIELD", "missing 'service_id'")
    service_id = resolver.resolve(svc_raw)
    if service_id is None:
        raise TelemetryRejected("UNKNOWN_SERVICE", f"service {svc_raw!r} is not a known service")

    name = raw["metric"]
    name = reg.get("aliases", {}).get(name, name) if isinstance(name, str) else name
    if not isinstance(name, str) or not _NAME.match(name):
        raise TelemetryRejected("INVALID_METRIC_NAME", f"metric name {name!r} must match {_NAME.pattern}")

    value, unit, warnings = _num(raw["value"]), raw.get("unit"), []
    spec = reg["metrics"].get(name)
    if spec:
        canon = spec["unit"]
        if unit is None or unit == canon:
            unit = canon
        elif unit in spec.get("convert_from", {}):
            value, unit = value * spec["convert_from"][unit], canon
        else:
            raise TelemetryRejected("UNIT_MISMATCH", f"{name} must be in {canon!r} (or convertible); got {unit!r}")
        if value < spec["min"] or (spec["max"] is not None and value > spec["max"]):
            raise TelemetryRejected("VALUE_OUT_OF_RANGE", f"{name}={value:g} outside [{spec['min']}, {spec['max']}]")
    else:
        if not isinstance(unit, str) or not unit:
            raise TelemetryRejected("UNIT_MISMATCH", f"unregistered metric {name!r} must carry an explicit unit")
        warnings.append("UNREGISTERED_METRIC")

    try:
        ts = to_utc_z(raw["timestamp"])
    except NormalizationError as e:
        raise TelemetryRejected("INVALID_TIMESTAMP", str(e))

    labels = raw.get("labels") or {}
    lim = reg["limits"]
    if not isinstance(labels, dict) or len(labels) > lim["max_labels"]:
        raise TelemetryRejected("INVALID_LABELS", f"labels must be an object with <= {lim['max_labels']} entries")
    clean = {}
    for k, v in labels.items():
        if not isinstance(k, str) or not k or isinstance(v, (dict, list)) or v is None or (isinstance(v, str) and len(v) > lim["max_label_value_length"]):
            raise TelemetryRejected("INVALID_LABELS", f"label {k!r} must be a short scalar")
        clean[k] = v if isinstance(v, (int, float, bool)) else str(v)

    source = raw.get("source", "application")
    if source not in SOURCES:
        raise TelemetryRejected("INVALID_SOURCE", f"source {source!r} not in {SOURCES}")
    return Metric(make_metric_id(service_id, name, clean, source, ts), service_id, name, value, unit, ts, clean, source), warnings
