"""Priority targets/deadlines. HIGH 10 min, MEDIUM 30 min, LOW 2 h are RESPONSE TARGETS, not repair-time predictions."""
from __future__ import annotations
import json
from datetime import datetime, timedelta
from functools import lru_cache

from ii_shared import contracts


@lru_cache(maxsize=None)
def _cfg() -> dict:
    return json.loads((contracts.shared_dir() / "constants" / "priority.json").read_text(encoding="utf-8"))


def response_target_minutes(priority: str) -> int:
    return _cfg()["response_target_minutes"][priority]


def provisional_priority(severity: str) -> tuple[str, list[str]]:
    """Anomaly severity -> (priority, rationale). PROVISIONAL until impact analysis assigns a reasoned priority."""
    p = _cfg()["provisional_from_anomaly_severity"][severity]
    return p, [f"provisional priority {p} derived from anomaly severity '{severity}'; impact analysis has not run yet"]


def response_deadline(detected_at: datetime, priority: str) -> datetime:
    return detected_at + timedelta(minutes=response_target_minutes(priority))
