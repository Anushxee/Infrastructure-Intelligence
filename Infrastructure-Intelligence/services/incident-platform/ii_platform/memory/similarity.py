"""Pure, explainable similarity between two incident signatures. weights sum to 1; score = sum(weight_i * component_i)."""
from __future__ import annotations
import json
from functools import lru_cache

from ii_shared import contracts

WEIGHTS = {"suspect": 0.30, "dependency_edges": 0.20, "metrics": 0.20, "affected_services": 0.15, "propagation_order": 0.15}
MIN_SCORE = 0.35
VERSION = "similarity-v1"


@lru_cache(maxsize=1)
def _kinds() -> dict:
    return json.loads((contracts.shared_dir() / "constants" / "runbooks.json").read_text(encoding="utf-8"))["service_kinds"]


def jaccard(a, b) -> float:
    a, b = set(a), set(b)
    return len(a & b) / len(a | b) if (a | b) else 0.0


def lcs_ratio(a: list, b: list) -> float:
    if not a or not b:
        return 0.0
    dp = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i, x in enumerate(a):
        for j, y in enumerate(b):
            dp[i + 1][j + 1] = dp[i][j] + 1 if x == y else max(dp[i][j + 1], dp[i + 1][j])
    return dp[-1][-1] / max(len(a), len(b))


def score(cur: dict, prev: dict) -> dict:
    kinds = _kinds()
    s1, s2 = cur.get("suspect"), prev.get("suspect")
    if s1 and s1 == s2:
        suspect, why_s = 1.0, f"same primary suspect {s1}"
    elif s1 and s2 and kinds.get(s1) and kinds.get(s1) == kinds.get(s2):
        suspect, why_s = 0.5, f"suspects {s1} and {s2} are the same kind of component ({kinds[s1]})"
    else:
        suspect, why_s = 0.0, None
    edges = jaccard(cur.get("edges", []), prev.get("edges", []))
    metrics = jaccard(cur.get("metric_names", []), prev.get("metric_names", []))
    affected = jaccard(cur.get("affected_services", []), prev.get("affected_services", []))
    order = lcs_ratio(cur.get("chain", []), prev.get("chain", []))
    comp = {"suspect": suspect, "dependency_edges": edges, "metrics": metrics, "affected_services": affected, "propagation_order": order}
    total = round(sum(WEIGHTS[k] * v for k, v in comp.items()), 4)
    shared = lambda k: sorted(set(cur.get(k, [])) & set(prev.get(k, [])))
    reasons = ([why_s] if why_s else []) \
        + ([f"shared dependency edges: {', '.join(shared('edges'))}"] if edges else []) \
        + ([f"shared anomalous metrics: {', '.join(shared('metric_names'))}"] if metrics else []) \
        + ([f"shared affected services: {', '.join(shared('affected_services'))}"] if affected else []) \
        + ([f"similar propagation order ({round(order * 100)}% of the longer chain matches in order): {' -> '.join(cur['chain'])} vs {' -> '.join(prev['chain'])}"] if order else [])
    return {"score": total, "components": {k: round(v, 4) for k, v in comp.items()}, "weighted": {k: round(WEIGHTS[k] * v, 4) for k, v in comp.items()}, "reasons": reasons, "version": VERSION}
