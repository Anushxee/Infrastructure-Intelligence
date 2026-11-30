"""EvidenceGraph: the single place where 'does the evidence actually support this statement?' is decided.

A Claim (shared/contracts/evidence/claim.schema.json) is SUPPORTED only if every ref resolves AND the resolved
evidence ENTAILS the predicate (right type, right subject/object, right state) AND the stated provenance is not
stronger than the weakest supporting evidence. Anything else is reported with a precise status - never silently accepted.
"""
from __future__ import annotations
from dataclasses import dataclass, field

from ii_shared import contracts
from .models import Evidence, EvidenceConflict, PROVENANCE_ORDER, weakest

SUPPORTED, UNSUPPORTED, DANGLING, NO_EVIDENCE = "SUPPORTED", "UNSUPPORTED", "DANGLING", "NO_EVIDENCE"


class ClaimRejected(ValueError):
    def __init__(self, check: "ClaimCheck"):
        self.check = check
        super().__init__(f"{check.status}: {'; '.join(check.reasons)}")


@dataclass(frozen=True)
class ClaimCheck:
    status: str
    reasons: tuple[str, ...] = ()
    supporting: tuple[str, ...] = ()           # evidence_ids that entail the claim
    provenance: str | None = None              # weakest provenance among supporting evidence

    @property
    def ok(self) -> bool:
        return self.status == SUPPORTED


def _entails(pred: str, subject: str, obj: str | None, e: Evidence) -> str | None:
    """None when `e` entails the predicate, otherwise the reason it does not."""
    p, t = e.payload, e.evidence_type
    if pred == "depends_on":
        if t != "topology_edge":
            return f"{t} evidence cannot show a dependency"
        if (p.get("source"), p.get("target")) != (subject, obj):
            return f"edge is {p.get('source')}->{p.get('target')}, not {subject}->{obj}"
        if p.get("status") != "ACTIVE":
            return f"edge status is {p.get('status')}, not ACTIVE (an unobserved/broken edge does not show a live dependency)"
    elif pred == "observed_metric":
        if t != "metric":
            return f"{t} evidence is not a metric observation"
        if p.get("service_id") != subject or (obj is not None and p.get("metric") != obj):
            return "metric evidence is about a different service/metric"
    elif pred == "anomalous":
        if t != "anomaly":
            return f"{t} evidence is not an anomaly"
        if p.get("service_id") != subject or (obj is not None and p.get("metric") != obj):
            return "anomaly is about a different service/metric"
    elif pred == "topology_changed":
        if t != "topology_change":
            return f"{t} evidence is not a topology change"
        if subject not in (p.get("subject"), *p.get("services", [])) or (obj is not None and p.get("kind") != obj):
            return "topology change is about a different subject/kind"
    elif pred == "changed":
        if t != "change_event":
            return f"{t} evidence is not a change event"
        if p.get("service_id") != subject or (obj is not None and p.get("kind") != obj):
            return "change event is about a different service/kind"
    elif pred == "injected":
        if t != "scenario_ground_truth":
            return f"{t} evidence is not scenario ground truth"
        if p.get("service_id") != subject or (obj is not None and p.get("fault") != obj):
            return "scenario label is about a different service/fault"
    elif pred in ("recovered", "not_recovered"):
        if t != "recovery_observation":
            return f"{t} evidence is not a recovery observation"
        if p.get("subject") != subject:
            return "recovery observation is about a different subject"
        if bool(p.get("verified")) != (pred == "recovered"):
            return f"recovery observation says verified={p.get('verified')}"
    elif pred == "similar_to":
        if t != "historical_incident" or p.get("incident_id") != obj:
            return "no historical-incident evidence for that incident"
    else:
        return f"unknown predicate {pred!r}"
    return None


@dataclass
class MissingItem:
    subject: str
    kind: str           # no_evidence | stale | missing_telemetry | topology_stale | topology_unavailable | explicit
    detail: str

    def to_dict(self) -> dict:
        return {"subject": self.subject, "kind": self.kind, "detail": self.detail}


class EvidenceGraph:
    def __init__(self):
        self._by_id: dict[str, Evidence] = {}
        self._by_ref: dict[str, list[str]] = {}
        self._missing: list[MissingItem] = []
        self._expected: list[tuple[str, str]] = []

    # ---- store -------------------------------------------------------------------------------
    def add(self, e: Evidence) -> bool:
        """True when new; False for an identical re-delivery; EvidenceConflict when the id exists with other content."""
        old = self._by_id.get(e.evidence_id)
        if old is not None:
            if old.canonical() != e.canonical():
                raise EvidenceConflict(f"evidence {e.evidence_id} already exists with different content")
            return False
        self._by_id[e.evidence_id] = e
        self._by_ref.setdefault(e.source_ref, []).append(e.evidence_id)
        return True

    def __len__(self) -> int:
        return len(self._by_id)

    def get(self, ref: str) -> Evidence | None:
        """Resolve by evidence_id, else by source_ref (the latest observation wins)."""
        if ref in self._by_id:
            return self._by_id[ref]
        ids = self._by_ref.get(ref)
        if not ids:
            return None
        return max((self._by_id[i] for i in ids), key=lambda x: (x.observed_at, x.evidence_id))

    def all(self) -> list[Evidence]:
        return sorted(self._by_id.values(), key=lambda e: (e.observed_at, e.evidence_id))

    def by_type(self, t: str) -> list[Evidence]:
        return [e for e in self.all() if e.evidence_type == t]

    def about(self, service_id: str) -> list[Evidence]:
        return [e for e in self.all() if service_id in e.services()]

    def timeline(self, service_id: str | None = None) -> list[Evidence]:
        return self.about(service_id) if service_id else self.all()

    def coverage(self) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for e in self.all():
            for s in e.services():
                d = out.setdefault(s, {})
                d[e.evidence_type] = d.get(e.evidence_type, 0) + 1
        return out

    def derived_from(self, evidence_id: str) -> list[Evidence]:
        """Anomaly evidence is derived from the metric evidence it cites (resolved, never invented)."""
        e = self._by_id.get(evidence_id)
        if e is None or e.evidence_type != "anomaly":
            return []
        return [r for r in (self.get(x) for x in e.payload.get("metric_evidence_refs", [])) if r is not None]

    # ---- claims ------------------------------------------------------------------------------
    def validate_claim(self, claim: dict, strict: bool = False) -> ClaimCheck:
        refs = claim.get("evidence_refs") or []
        res = self._check(claim, refs)
        if strict and not res.ok:
            raise ClaimRejected(res)
        return res

    def _check(self, claim: dict, refs: list[str]) -> ClaimCheck:
        if not refs:
            return ClaimCheck(NO_EVIDENCE, ("a claim must cite evidence",))
        resolved, dangling = [], []
        for r in refs:
            e = self.get(r)
            (resolved if e else dangling).append(e or r)
        if dangling:
            return ClaimCheck(DANGLING, tuple(f"evidence ref {r!r} does not resolve" for r in dangling))
        pred, subj, obj = claim["predicate"], claim["subject"], claim.get("object")
        good, why = [], []
        for e in resolved:
            r = _entails(pred, subj, obj, e)
            (good.append(e) if r is None else why.append(f"{e.evidence_id}: {r}"))
        if not good:
            return ClaimCheck(UNSUPPORTED, tuple(why))
        prov = weakest(e.provenance for e in good)
        stated = claim.get("provenance")
        if stated is not None and PROVENANCE_ORDER[stated] < PROVENANCE_ORDER[prov]:
            return ClaimCheck(UNSUPPORTED, (f"claim says {stated} but the supporting evidence is only {prov}",), tuple(e.evidence_id for e in good), prov)
        return ClaimCheck(SUPPORTED, (), tuple(sorted(e.evidence_id for e in good)), prov)

    def claim_dict(self, predicate: str, subject: str, obj: str | None, evidence_refs: list[str]) -> dict:
        """Build an emittable Claim. Provenance is DERIVED from the evidence; unsupported claims raise ClaimRejected."""
        c = {"predicate": predicate, "subject": subject, "object": obj, "evidence_refs": sorted(set(evidence_refs))}
        chk = self._check(c, c["evidence_refs"])           # no stated provenance: it is derived below, never asserted
        if not chk.ok:
            raise ClaimRejected(chk)
        c["provenance"] = chk.provenance
        contracts.validate("evidence/claim.schema.json", c)
        return c

    # ---- missing evidence ----------------------------------------------------------------------
    def add_missing(self, subject: str, kind: str, detail: str) -> None:
        m = MissingItem(subject, kind, detail)
        if all((x.subject, x.kind, x.detail) != (m.subject, m.kind, m.detail) for x in self._missing):
            self._missing.append(m)

    def add_freshness(self, service_id: str, metric: str, state: str, detail: str | None = None) -> None:
        if state == "MISSING":
            self.add_missing(f"{service_id}/{metric}", "missing_telemetry", detail or f"no {metric} telemetry ever received for {service_id}")
        elif state == "STALE":
            self.add_missing(f"{service_id}/{metric}", "stale", detail or f"{metric} telemetry for {service_id} is stale")

    def add_correlation_flags(self, result: dict) -> None:
        """Absorb the honesty flags of a CORRELATION_RESULT payload."""
        if not result.get("topology_available", True):
            self.add_missing("topology", "topology_unavailable", "no topology snapshot was available to the correlator")
        elif result.get("topology_stale"):
            self.add_missing("topology", "topology_stale", "topology knowledge is stale; dependency links were down-weighted")

    def expect(self, subject: str, evidence_type: str) -> None:
        """Declare that evidence of this type SHOULD exist for the subject; absence is then reported, not hidden."""
        if (subject, evidence_type) not in self._expected:
            self._expected.append((subject, evidence_type))

    def missing_items(self) -> list[MissingItem]:
        out = list(self._missing)
        cov = self.coverage()
        for subj, t in self._expected:
            if cov.get(subj, {}).get(t, 0) == 0:
                out.append(MissingItem(subj, "no_evidence", f"no {t} evidence for {subj}"))
        return sorted(out, key=lambda m: (m.subject, m.kind, m.detail))

    # ---- persistence ---------------------------------------------------------------------------
    def to_dict(self) -> dict:
        return {"evidence": [e.to_dict() for e in self.all()], "missing": [m.to_dict() for m in self._missing], "expected": [list(x) for x in self._expected]}

    @classmethod
    def from_dict(cls, d: dict) -> "EvidenceGraph":
        g = cls()
        for e in d["evidence"]:
            g.add(Evidence.from_dict(e))
        for m in d.get("missing", []):
            g.add_missing(m["subject"], m["kind"], m["detail"])
        for s, t in d.get("expected", []):
            g.expect(s, t)
        return g
