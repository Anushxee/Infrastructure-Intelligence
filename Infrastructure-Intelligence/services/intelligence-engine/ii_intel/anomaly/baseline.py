"""Deterministic rolling baseline: mean, sample std, epsilon floor, minimum sample count.

Pure arithmetic (math.fsum, two-pass): identical input -> bit-identical output, and arrival order is irrelevant
because points are sorted by (timestamp, metric_id) before use.
"""
from __future__ import annotations
import math

from ..telemetry.models import Metric
from .base import Baseline


def compute_baseline(points: list[Metric], window_start: str, window_end: str, *, min_samples: int, epsilon_rel: float, epsilon_abs: float) -> Baseline | None:
    """None when there are fewer than min_samples points (caller must report INSUFFICIENT_BASELINE)."""
    vals = [p.value for p in sorted(points, key=lambda p: (p.timestamp, p.metric_id))]
    n = len(vals)
    if n < max(min_samples, 2):
        return None
    mean = math.fsum(vals) / n
    std = math.sqrt(math.fsum((v - mean) ** 2 for v in vals) / (n - 1))
    floor = max(epsilon_rel * abs(mean), epsilon_abs)
    eff = max(std, floor)
    return Baseline(mean, std, eff, n, window_start, window_end, floored=eff > std)
