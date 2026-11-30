"""Parser/aggregator for the Nimbus Store request log (the MVP's existing 'basic request log').

Emitted by every Nimbus service:   [product-service] GET /products/3 -> 200 (12ms)
`docker logs --timestamps` prefixes an RFC3339 timestamp, which is REQUIRED (a line without a time cannot be
placed on a timeline, so it is counted as unparseable instead of being guessed).

Aggregation per (service, route) and per service ('*') over a fixed window:
  request_count, request_latency_ms{stat=mean|p95}, error_rate (status>=400), http_5xx_rate (status>=500)
"""
from __future__ import annotations
import math, re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

_LINE = re.compile(r"^(?:(?P<ts>\d{4}-\d{2}-\d{2}T[\d:.]+(?:Z|[+-]\d{2}:\d{2})?)\s+)?\[(?P<svc>[a-z0-9_.-]+)\]\s+(?P<method>[A-Z]+)\s+(?P<path>\S+)\s+->\s+(?P<status>\d{3})\s+\((?P<ms>\d+)ms\)\s*$")
_ID = re.compile(r"/\d+(?=/|$)")


@dataclass(frozen=True)
class RequestSample:
    ts: datetime
    service: str
    method: str
    route: str
    status: int
    latency_ms: float


def normalize_route(path: str) -> str:
    return _ID.sub("/:id", path.split("?", 1)[0]) or "/"


def parse_lines(lines) -> tuple[list[RequestSample], int]:
    """-> (samples, unparseable_count). Never raises on bad input."""
    out, bad = [], 0
    for ln in lines:
        m = _LINE.match(ln.strip())
        if not m or not m["ts"]:
            bad += 1; continue
        try:
            ts = datetime.fromisoformat(m["ts"].replace("Z", "+00:00"))
        except ValueError:
            bad += 1; continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        out.append(RequestSample(ts.astimezone(timezone.utc), m["svc"], m["method"], normalize_route(m["path"]), int(m["status"]), float(m["ms"])))
    return out, bad


def _p95(vals: list[float]) -> float:
    s = sorted(vals); return s[max(0, math.ceil(0.95 * len(s)) - 1)]


def aggregate(samples: list[RequestSample], window_start: datetime, window_end: datetime) -> list[dict]:
    """Raw samples stamped at window_end; only requests in [window_start, window_end) are counted."""
    groups = defaultdict(list)
    for s in samples:
        if window_start <= s.ts < window_end:
            groups[(s.service, s.route)].append(s); groups[(s.service, "*")].append(s)
    ts, out = window_end.astimezone(timezone.utc).isoformat(), []
    for (svc, route), rows in sorted(groups.items()):
        n, lat = len(rows), [r.latency_ms for r in rows]
        base = {"service": svc, "timestamp": ts, "source": "application"}
        out += [
            {**base, "metric": "request_count", "value": n, "unit": "count", "labels": {"route": route}},
            {**base, "metric": "request_latency_ms", "value": sum(lat) / n, "unit": "ms", "labels": {"route": route, "stat": "mean"}},
            {**base, "metric": "request_latency_ms", "value": _p95(lat), "unit": "ms", "labels": {"route": route, "stat": "p95"}},
            {**base, "metric": "error_rate", "value": sum(r.status >= 400 for r in rows) / n, "unit": "ratio", "labels": {"route": route}},
            {**base, "metric": "http_5xx_rate", "value": sum(r.status >= 500 for r in rows) / n, "unit": "ratio", "labels": {"route": route}},
        ]
    return out
