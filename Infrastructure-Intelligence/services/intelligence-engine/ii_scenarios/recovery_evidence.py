"""Verification -> RECOVERY_EVIDENCE payload (Stage 15). Pure: every check below is an OBSERVATION the verifier made from telemetry; nothing is inferred from
'the mitigation command succeeded'. `verified` is true ONLY IF every individual check passed (and there is at least one)."""
from __future__ import annotations
import uuid
from datetime import datetime, timedelta

NS = uuid.UUID("5d3f2c1e-7b0a-4f6e-9d41-15a0e57a9c15")


def _kind(o: dict) -> str:
    if o["check"] == "stability_window":
        return "stability_window"
    return "dependency" if "[peer=" in o["subject"] else "telemetry"        # edge (service->peer) series = dependency health; everything else = service telemetry


def build_checks(ver, observed_at: str) -> list[dict]:
    checks = [{"check": _kind(o), "passed": bool(o["ok"]), "observed_at": observed_at, "detail": f"{o['subject']}: {o['detail']}"[:900]} for o in ver.observations]
    # an explicit regression check: the fault coming BACK after mitigation is a separate, named failure (never hidden in an aggregate)
    checks.append({"check": "regression", "passed": not ver.regressed, "observed_at": observed_at,
                   "detail": ("no series returned to anomalous after mitigation" if not ver.regressed else "returned after mitigation: " + ", ".join(ver.regressed))[:900]})
    return checks


def build_event(*, run_id: str, incident_id: str, ver, t0: datetime) -> dict:
    observed = (t0 + timedelta(seconds=ver.window_observed_s)).strftime("%Y-%m-%dT%H:%M:%SZ")
    checks = build_checks(ver, observed)
    verified = all(c["passed"] for c in checks)
    assert verified == bool(ver.verified), "verifier verdict and its own checks disagree"      # an impossible state must fail loudly, not publish a false RESOLVED path
    return {"event_id": str(uuid.uuid5(NS, f"recovery|{run_id}")), "event_type": "RECOVERY_EVIDENCE", "schema_version": 1, "occurred_at": observed, "producer": "intelligence-engine",
            "correlation_id": str(uuid.uuid5(NS, f"corr|{run_id}")), "incident_id": incident_id,
            "payload": {"scenario_run_id": run_id, "verified": verified, "checks": checks}}
