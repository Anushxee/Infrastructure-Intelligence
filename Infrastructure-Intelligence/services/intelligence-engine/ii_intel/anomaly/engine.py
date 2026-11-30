"""Stateful anomaly engine over a TelemetryStore.

Per series:  reference window (baseline_window_s BEFORE the evaluation window)  vs  evaluation window (eval_window_s).
* Baseline never includes the window being judged, nor points from earlier anomaly episodes (no self-contamination).
* While an episode is active the baseline is FROZEN, so a long incident cannot normalise itself.
* One ANOMALY per episode (no alert spam); the episode closes after `clear_confirmations` normal points -> RECOVERED.
Evaluate in chronological order (earlier `now` than the last evaluation raises).
"""
from __future__ import annotations
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from ..telemetry.store import TelemetryStore
from .base import Baseline, DetectionResult, load_config
from .zscore import ZScoreDetector


def _dt(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def _z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass
class _State:
    active: bool = False
    frozen: Baseline | None = None
    last_now: str | None = None
    episode_start: str | None = None
    past_episodes: list[tuple[str, str]] = field(default_factory=list)


class AnomalyEngine:
    def __init__(self, store: TelemetryStore, detector: ZScoreDetector | None = None, config: dict | None = None):
        self.store = store
        self.cfg = config or load_config()
        self.detector = detector or ZScoreDetector(self.cfg)
        self._state: dict[tuple, _State] = {}

    def active_episodes(self) -> list[tuple]:
        return sorted(k for k, s in self._state.items() if s.active)

    def evaluate_series(self, key: tuple, now: str) -> DetectionResult:
        st = self._state.setdefault(key, _State())
        if st.last_now is not None and _dt(now) < _dt(st.last_now):
            raise ValueError(f"evaluation time {now} is earlier than the previous evaluation {st.last_now}")
        st.last_now = now
        svc, metric, labels, source = key
        lab = dict(labels)
        end = _z(_dt(now) + timedelta(microseconds=1))                       # include a sample stamped exactly at `now`
        w_start = _z(_dt(now) - timedelta(seconds=self.cfg["eval_window_s"]))
        window = list(self.store.window(svc, metric, w_start, end, lab, source).points)

        if st.active:
            if not window:
                return DetectionResult("NO_DATA", key, st.frozen, None, "episode active but no samples in window")
            if self.detector.clear_check(window, st.frozen):
                st.active, st.frozen = False, None
                st.past_episodes.append((st.episode_start, now)); st.episode_start = None
                return DetectionResult("RECOVERED", key, None, None, "last samples back within baseline")
            return DetectionResult("ONGOING", key, st.frozen, None, "episode continues against frozen baseline")

        r_start = _z(_dt(w_start) - timedelta(seconds=self.cfg["baseline_window_s"]))
        ref = [p for p in self.store.window(svc, metric, r_start, w_start, lab, source).points
               if not any(a <= p.timestamp <= b for a, b in st.past_episodes)]
        res = self.detector.evaluate(ref, window, now, window_start=w_start, series_key=key)
        if res.status == "ANOMALY":
            st.active, st.frozen, st.episode_start = True, res.baseline, w_start
        return res

    def evaluate_all(self, now: str) -> list[DetectionResult]:
        return [self.evaluate_series(k, now) for k in self.store.series_keys()]
