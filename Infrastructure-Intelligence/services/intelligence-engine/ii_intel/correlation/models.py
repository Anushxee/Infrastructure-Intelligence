"""Correlation model: a Symptom is anything abnormal we can place on a timeline (an anomaly or a topology change).
Two symptoms are LINKED only for a stated, evidenced reason (see engine.pair_link). Nothing is grouped on vibes."""
from __future__ import annotations
import json, re, uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from ii_shared import contracts

CORR_NS = uuid.UUID("2b7c9f40-6d1e-4a8b-9c33-0e5f7a1d8b55")
_EDGE = re.compile(r"^([a-z0-9][a-z0-9_.-]*)->([a-z0-9][a-z0-9_.-]*):(\d+)$")


@lru_cache(maxsize=None)
def _cfg(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_config(path=None) -> dict:
    return dict(_cfg(str(path or contracts.shared_dir() / "constants" / "correlation.json")))


def parse_ts(ts: str | datetime) -> datetime:
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class Symptom:
    symptom_id: str
    kind: str                                  # "anomaly" | "topology_change"
    services: tuple[str, ...]                  # normalized service_ids this symptom is about
    at: datetime
    evidence_refs: tuple[str, ...] = ()        # underlying observations (metric ids) - used for the shared_evidence link
    topology_ref: str | None = None            # service_id / edge_id for topology-change symptoms
    scenario_run_id: str | None = None         # optional experiment context (never required)


def from_anomaly(payload: dict, scenario_run_id: str | None = None) -> Symptom:
    return Symptom(payload["anomaly_id"], "anomaly", (payload["service_id"],), parse_ts(payload["window_end"]), tuple(payload.get("evidence_refs", [])), None, scenario_run_id)


NEGATIVE_TOPOLOGY_EVENTS = {"SERVICE_DISAPPEARED", "EDGE_BROKEN"}      # recoveries / discoveries / staleness are NOT symptoms


def from_graph_event(ev) -> Symptom | None:
    """GraphEvent (Stage 1) -> Symptom, only for evidence-backed negative changes. Everything else is not a symptom."""
    if ev.kind not in NEGATIVE_TOPOLOGY_EVENTS:
        return None
    if ev.kind == "EDGE_BROKEN":
        m = _EDGE.match(ev.subject)
        services = (m.group(1), m.group(2)) if m else ()
    else:
        services = (ev.subject,)
    return Symptom(str(uuid.uuid5(CORR_NS, f"topology|{ev.kind}|{ev.subject}|{ev.at}")), "topology_change", services, parse_ts(ev.at), (), ev.subject)


@dataclass(frozen=True)
class Link:
    a: str
    b: str
    kind: str
    strength: float
    evidence_refs: tuple[str, ...]             # NEVER empty: a link without evidence cannot exist
    edges: tuple[str, ...] = ()                # topology edge_ids on the path (empty for non-topology links)
    via: tuple[str, ...] = ()                  # intermediate / common services on the path

    def __post_init__(self):
        if not self.evidence_refs:
            raise ValueError("a correlation link must carry evidence")
        # symmetric relation => canonical, arrival-order-independent representation
        for f in ("evidence_refs", "edges", "via"):
            object.__setattr__(self, f, tuple(sorted(getattr(self, f))))

    def key(self) -> tuple[str, str]:
        return (self.a, self.b) if self.a < self.b else (self.b, self.a)


@dataclass
class Group:
    candidate_id: str
    seq: int                                   # arrival order of its first symptom (lower = older)
    symptoms: dict[str, Symptom] = field(default_factory=dict)
    links: dict[tuple[str, str], Link] = field(default_factory=dict)
    merged_candidates: list[str] = field(default_factory=list)


@dataclass
class CorrelationUpdate:
    candidate_id: str
    symptom_id: str
    is_new_group: bool
    duplicate: bool
    merged_candidates: list[str]
    result: dict                               # CORRELATION_RESULT payload (contract-valid)
