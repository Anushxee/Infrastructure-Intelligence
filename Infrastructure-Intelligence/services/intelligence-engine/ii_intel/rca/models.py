"""RCA model. A Hypothesis is a candidate root-cause service with a per-signal score breakdown; every positive signal carries the
evidence ids it rests on. Nothing here is a free-text claim: reasons are generated from the signal facts."""
from __future__ import annotations
import json, uuid
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from ii_shared import contracts

RCA_NS = uuid.UUID("5d0e8c1a-3b7f-4e26-a9d4-71c2f0b86e13")
SIGNALS = ("temporal_precedence", "dependency_centrality", "symptom_coverage", "change_correlation", "metric_strength")


@lru_cache(maxsize=None)
def _cfg(path: str) -> dict:
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    if set(d["weights"]) != set(SIGNALS):
        raise ValueError(f"rca weights must be exactly {SIGNALS}")
    if abs(sum(d["weights"].values()) - 1.0) > 1e-9 or any(w < 0 for w in d["weights"].values()):
        raise ValueError("rca weights must be non-negative and sum to 1")
    if any(not 0 < v <= 1 for v in d["completeness"].values()):
        raise ValueError("rca completeness penalties must be in (0, 1]: a penalty can only lower confidence")
    return d


def load_config(path=None) -> dict:
    return json.loads(json.dumps(_cfg(str(path or contracts.shared_dir() / "constants" / "rca.json"))))


@dataclass(frozen=True)
class Signal:
    name: str
    value: float                       # 0..1
    weight: float
    reason: str                        # generated from `facts`
    facts: dict = field(compare=False, default_factory=dict)
    evidence_ids: tuple[str, ...] = ()

    @property
    def contribution(self) -> float:
        return self.value * self.weight


@dataclass(frozen=True)
class Hypothesis:
    entity_id: str
    score: float
    confidence: float
    signals: tuple[Signal, ...]
    reasons: tuple[str, ...]
    evidence_ids: tuple[str, ...]
    provenance: str
    own_symptoms: bool
    penalties: tuple[tuple[str, float], ...] = ()

    @property
    def positive_signals(self) -> int:
        return sum(1 for s in self.signals if s.value > 0)


@dataclass
class RcaResult:
    payload: dict                       # RCA_RESULT payload (contract-valid)
    hypotheses: list[Hypothesis]
    excluded_evidence_ids: list[str]    # ground-truth / evaluation-context evidence that was seen and deliberately NOT used
    version: str

    def explain(self) -> dict:
        return {"version": self.version, "excluded_evidence_ids": self.excluded_evidence_ids,
                "hypotheses": [{"entity_id": h.entity_id, "score": h.score, "confidence": h.confidence, "provenance": h.provenance,
                                "penalties": dict(h.penalties), "signals": {s.name: {"value": round(s.value, 4), "weight": s.weight, "contribution": round(s.contribution, 4),
                                "evidence_ids": list(s.evidence_ids), "facts": s.facts} for s in h.signals}} for h in self.hypotheses]}
