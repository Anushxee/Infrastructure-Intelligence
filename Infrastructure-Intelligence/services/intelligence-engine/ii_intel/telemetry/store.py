"""In-memory time-series store with explicit duplicate / out-of-order / stale / missing semantics.

Ingest outcomes
  ACCEPTED   new observation stored (sorted by timestamp, so arrival order never matters)
  DUPLICATE  identical re-delivery (same series+timestamp+value): idempotent no-op
  CONFLICT   same series+timestamp but DIFFERENT value: first write kept, conflict reported (never silently overwritten)
  REJECTED   invalid (see code) or older than the retention horizon (TOO_OLD)

'late' = accepted, but older than the series' newest point by more than late_tolerance_seconds.
Timestamps in the future are ACCEPTED with FUTURE_TIMESTAMP (clock skew is itself a signal - scenario).
"""
from __future__ import annotations
import bisect, json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .models import Metric, ServiceResolver, TelemetryRejected, load_registry, normalize_sample


def _dt(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


@dataclass(frozen=True)
class IngestResult:
    status: str                       # ACCEPTED | DUPLICATE | CONFLICT | REJECTED
    metric_id: str | None = None
    code: str | None = None
    message: str | None = None
    late: bool = False
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class WindowResult:
    points: tuple[Metric, ...]
    quality: str                      # OBSERVED | MISSING  (MISSING = no data, which is NOT the same as 'normal')


@dataclass(frozen=True)
class Freshness:
    service_id: str
    metric: str
    state: str                        # FRESH | STALE | MISSING
    last_timestamp: str | None
    age_seconds: float | None
    expected_interval_s: float

    @property
    def missing_evidence(self) -> str | None:
        if self.state == "MISSING":
            return f"no {self.metric} telemetry has ever been received for {self.service_id}"
        if self.state == "STALE":
            return f"{self.metric} telemetry for {self.service_id} is stale (last sample {self.age_seconds:.0f}s old; expected every {self.expected_interval_s:g}s)"
        return None


class TelemetryStore:
    def __init__(self, resolver: ServiceResolver | None = None, registry: dict | None = None, clock=None):
        self.registry = registry or load_registry()
        self.limits = self.registry["limits"]
        self.resolver = resolver or ServiceResolver()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._series: dict[tuple, list[Metric]] = {}          # sorted by (timestamp, metric_id)
        self._by_id: dict[tuple, Metric] = {}                 # (series_key, timestamp) -> Metric
        self.rejections: list[IngestResult] = []

    # ---- ingestion ------------------------------------------------------------------------------
    def ingest_raw(self, raw: dict) -> IngestResult:
        try:
            m, warns = normalize_sample(raw, self.resolver, self.registry)
        except TelemetryRejected as e:
            r = IngestResult("REJECTED", None, e.code, e.message)
            self.rejections.append(r); return r
        return self.ingest(m, tuple(warns))

    def ingest(self, m: Metric, warnings: tuple[str, ...] = ()) -> IngestResult:
        key = m.series_key
        existing = self._by_id.get((key, m.timestamp))
        if existing is not None:
            if existing.value == m.value:
                return IngestResult("DUPLICATE", existing.metric_id)
            r = IngestResult("CONFLICT", existing.metric_id, "CONFLICTING_DUPLICATE",
                             f"{m.metric} on {m.service_id} at {m.timestamp} already recorded as {existing.value:g}; got {m.value:g}. First write kept.")
            self.rejections.append(r); return r
        series = self._series.setdefault(key, [])
        newest = _dt(series[-1].timestamp) if series else None
        t = _dt(m.timestamp)
        if newest is not None and (newest - t).total_seconds() > self.limits["max_age_seconds"]:
            r = IngestResult("REJECTED", None, "TOO_OLD", f"{m.timestamp} is older than the {self.limits['max_age_seconds']}s retention horizon")
            self.rejections.append(r); return r
        late = newest is not None and (newest - t).total_seconds() > self.limits["late_tolerance_seconds"]
        w = list(warnings)
        if (t - self._clock()).total_seconds() > self.limits["future_skew_seconds"]:
            w.append("FUTURE_TIMESTAMP")
        if late:
            w.append("LATE_ARRIVAL")
        bisect.insort(series, m, key=lambda x: (x.timestamp, x.metric_id))
        self._by_id[(key, m.timestamp)] = m
        self._evict(key, series)
        return IngestResult("ACCEPTED", m.metric_id, late=late, warnings=tuple(w))

    def _evict(self, key, series):
        horizon = _dt(series[-1].timestamp)
        while len(series) > self.limits["max_points_per_series"] or (horizon - _dt(series[0].timestamp)).total_seconds() > self.limits["max_age_seconds"]:
            old = series.pop(0); self._by_id.pop((key, old.timestamp), None)

    # ---- queries --------------------------------------------------------------------------------
    def _matching(self, service_id, metric, labels=None, source=None):
        for (sid, met, lab, src), pts in self._series.items():
            if sid == service_id and met == metric and (source is None or src == source) and (labels is None or dict(lab) == labels):
                yield pts

    def window(self, service_id: str, metric: str, start: str, end: str, labels: dict | None = None, source: str | None = None) -> WindowResult:
        """Points with start <= timestamp < end, chronological. Empty => quality MISSING."""
        s, e = _dt(start), _dt(end)
        pts = sorted((p for series in self._matching(service_id, metric, labels, source) for p in series if s <= _dt(p.timestamp) < e),
                     key=lambda p: (p.timestamp, p.metric_id))
        return WindowResult(tuple(pts), "OBSERVED" if pts else "MISSING")

    def latest(self, service_id: str, metric: str, labels: dict | None = None, source: str | None = None) -> Metric | None:
        cands = [series[-1] for series in self._matching(service_id, metric, labels, source) if series]
        return max(cands, key=lambda p: p.timestamp) if cands else None

    def series_keys(self) -> list[tuple]:
        return sorted(self._series)

    def __len__(self) -> int:
        return sum(len(v) for v in self._series.values())

    def freshness(self, service_id: str, metric: str, now: str, expected_interval_s: float, labels=None, source=None) -> Freshness:
        last = self.latest(service_id, metric, labels, source)
        if last is None:
            return Freshness(service_id, metric, "MISSING", None, None, expected_interval_s)
        age = (_dt(now) - _dt(last.timestamp)).total_seconds()
        stale = age > expected_interval_s * self.limits["stale_after_intervals"]
        return Freshness(service_id, metric, "STALE" if stale else "FRESH", last.timestamp, age, expected_interval_s)

    def freshness_report(self, expectations: list[dict], now: str) -> list[Freshness]:
        """expectations: [{service_id, metric, expected_interval_s}]"""
        return [self.freshness(x["service_id"], x["metric"], now, x["expected_interval_s"], x.get("labels"), x.get("source")) for x in expectations]

    # ---- persistence (JSON lines; replay is idempotent) --------------------------------------------
    def dump_jsonl(self, path) -> int:
        p = Path(path); p.parent.mkdir(parents=True, exist_ok=True)
        rows = sorted((m for s in self._series.values() for m in s), key=lambda m: (m.timestamp, m.metric_id))
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text("".join(json.dumps(m.to_dict(), separators=(",", ":")) + "\n" for m in rows), encoding="utf-8"); tmp.replace(p)
        return len(rows)

    def load_jsonl(self, path) -> dict:
        counts: dict[str, int] = {}
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = self.ingest(Metric.from_dict(json.loads(line))); counts[r.status] = counts.get(r.status, 0) + 1
        return counts
