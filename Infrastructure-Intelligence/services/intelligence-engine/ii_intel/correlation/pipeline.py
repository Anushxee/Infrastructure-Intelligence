"""Detector -> correlator -> events, in the ORDER the platform requires.

For each anomaly: [ANOMALY_DETECTED (correlation_id = incident_candidate_id), CORRELATION_RESULT].
The anomaly comes FIRST: it creates/attaches the incident that the correlation result then attaches to."""
from __future__ import annotations

from ..anomaly import Anomaly, build_event
from .engine import Correlator
from .events import build_correlation_event


def correlate_and_emit(correlator: Correlator, anomaly: Anomaly, scenario_run_id: str | None = None) -> list[dict]:
    update = correlator.add_anomaly(anomaly.to_payload(), scenario_run_id)
    return [build_event(anomaly, correlation_id=update.candidate_id), build_correlation_event(update.result)]
