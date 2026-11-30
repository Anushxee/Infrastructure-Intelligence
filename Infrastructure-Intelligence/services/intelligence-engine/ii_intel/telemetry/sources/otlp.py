"""Defensive OTLP/JSON metrics adapter -> raw samples for normalize_sample().

Supports gauge, sum and histogram mean observations. Resource `service.name` is
preserved as the service identifier and resolved against the known topology by
the caller. Unsupported or malformed portions are reported, not raised as 500s.
"""
from __future__ import annotations
from datetime import datetime, timezone
import math


def _attrs(lst) -> dict:
    out = {}
    if not isinstance(lst, list):
        return out
    for a in lst:
        if not isinstance(a, dict) or not isinstance(a.get("key"), str):
            continue
        v = a.get("value", {})
        if not isinstance(v, dict):
            continue
        for k in ("stringValue", "intValue", "doubleValue", "boolValue"):
            if k in v:
                try:
                    value = int(v[k]) if k == "intValue" else (float(v[k]) if k == "doubleValue" else v[k])
                except (TypeError, ValueError, OverflowError):
                    break
                if isinstance(value, float) and not math.isfinite(value):
                    break
                out[a["key"]] = value
                break
    return out


def _ts(nano) -> str:
    value = int(nano)
    if value <= 0:
        raise ValueError("timeUnixNano must be positive")
    return datetime.fromtimestamp(value / 1e9, tz=timezone.utc).isoformat()


def otlp_to_raw_samples(doc: dict, source: str = "application") -> tuple[list[dict], list[str]]:
    samples, problems = [], []
    if not isinstance(doc, dict):
        return samples, ["OTLP document must be an object"]
    resource_metrics = doc.get("resourceMetrics", [])
    if not isinstance(resource_metrics, list):
        return samples, ["resourceMetrics must be an array"]
    for rm in resource_metrics:
        if not isinstance(rm, dict):
            problems.append("resourceMetrics entry must be an object")
            continue
        resource = rm.get("resource", {})
        ra = _attrs(resource.get("attributes")) if isinstance(resource, dict) else {}
        service = ra.get("service.name")
        scopes = rm.get("scopeMetrics", [])
        if not isinstance(scopes, list):
            problems.append("scopeMetrics must be an array")
            continue
        for sm in scopes:
            if not isinstance(sm, dict):
                problems.append("scopeMetrics entry must be an object")
                continue
            metrics = sm.get("metrics", [])
            if not isinstance(metrics, list):
                problems.append("metrics must be an array")
                continue
            for m in metrics:
                if not isinstance(m, dict):
                    problems.append("metric entry must be an object")
                    continue
                name = m.get("name")
                kind = next((k for k in ("gauge", "sum", "histogram") if k in m), None)
                if kind is None:
                    problems.append(f"{name}: unsupported metric type")
                    continue
                block = m.get(kind)
                if not isinstance(block, dict) or not isinstance(block.get("dataPoints", []), list):
                    problems.append(f"{name}: malformed {kind} dataPoints")
                    continue
                for dp in block.get("dataPoints", []):
                    try:
                        if not isinstance(dp, dict):
                            raise TypeError("data point must be an object")
                        if kind == "histogram":
                            count = int(dp.get("count", 0))
                            if count <= 0:
                                continue
                            value, extra = float(dp["sum"]) / count, {"aggregation": "mean"}
                        else:
                            value = float(dp["asDouble"] if "asDouble" in dp else dp["asInt"])
                            extra = {}
                        if not math.isfinite(value):
                            raise ValueError("value must be finite")
                        if not isinstance(name, str) or not name:
                            raise ValueError("metric name is missing")
                        if not isinstance(service, str) or not service:
                            raise ValueError("resource service.name is missing")
                        samples.append({"service": service, "metric": name, "value": value, "unit": m.get("unit") or None,
                                        "timestamp": _ts(dp["timeUnixNano"]), "labels": {**_attrs(dp.get("attributes")), **extra}, "source": source})
                    except (KeyError, ValueError, TypeError, OverflowError, OSError) as e:
                        problems.append(f"{name}: malformed data point ({type(e).__name__})")
    return samples, problems
