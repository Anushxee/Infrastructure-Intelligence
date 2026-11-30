"""Judge a scenario run against its OWN evaluation_rules, from what the pipeline actually produced.

This is the ONLY place scenario ground truth / expectations are read. The engines never see them (a test swaps the ground truth and proves the
RCA output is unchanged). Pure function: no I/O, no clock. Honest by construction:
  * RCA correctness distinguishes WRONG suspect from ABSTAINED (UNCERTAIN, no suspect) - abstaining is never counted as correct;
  * priority is MEASURED against the scenario author's expectation but is not part of PASS/FAIL (priority accuracy is a Stage 20 metric);
  * a run whose recovery was not executed can be at most PARTIAL; times are SIMULATED time (the world's clock), labelled as such.
"""
from __future__ import annotations
from datetime import datetime, timezone

from .contract import Scenario

VERDICTS = ("PASS", "PARTIAL", "FAIL")


def _dt(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)


def judge(scn: Scenario, outcome, verification=None) -> dict:
    """outcome: runner.DetectOutcome; verification: runner.Verification | None. Returns {verdict, checks, metrics, notes}."""
    if verification is not None:
        return with_recovery(scn, judge(scn, outcome, None), verification)
    d, rules = scn.d, scn.rules
    checks: list[dict] = []

    def check(name: str, ok: bool, detail: str) -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    fault_start = _dt(outcome.fault_start)
    lat = [(_dt(v) - fault_start).total_seconds() for v in outcome.first_anomaly.values() if _dt(v) >= fault_start]
    detect_s = min(lat) if lat else None
    incidents = sorted(set(outcome.incident_ids.values()))
    corr, rca, imp = outcome.correlation or {}, outcome.rca or {}, outcome.impact or {}
    post_fault = outcome.raw_alerts - outcome.baseline_false_positives

    check("detected", detect_s is not None and post_fault >= rules["min_detect"] and detect_s <= rules["max_detection_latency_s"],
          f"{post_fault} alert(s) after the fault started (need >= {rules['min_detect']}); first after {detect_s if detect_s is not None else 'never'}s (limit {rules['max_detection_latency_s']}s, simulated time)")
    check("no_false_positives", outcome.baseline_false_positives == 0, f"{outcome.baseline_false_positives} anomaly(ies) before the fault started")
    check("incident_count", 1 <= len(incidents) <= rules["max_incidents"], f"{len(incidents)} incident(s) opened (allowed 1..{rules['max_incidents']})")
    raw, grouped = corr.get("alert_count_raw", 0), max(1, corr.get("alert_count_grouped", 1))
    check("alert_compression", raw / grouped >= rules["min_alert_compression"], f"{raw} raw alert(s) -> {grouped} incident candidate(s) = x{raw / grouped:.1f} (need >= x{rules['min_alert_compression']})")

    suspect, state = rca.get("primary_suspect"), rca.get("confidence_state")
    accepted = rules["acceptable_root_causes"]
    ranked = [h["entity_id"] for h in rca.get("hypotheses", [])]
    rank = next((i + 1 for i, e in enumerate(ranked) if e in accepted), None)
    if suspect is None:
        rca_outcome = "ABSTAINED"
        rca_ok = bool(rules.get("allow_uncertain_rca")) and state == "UNCERTAIN"
        detail = f"no primary suspect ({state}); the true cause was ranked #{rank if rank else 'not at all'}" + ("; allowed for this scenario" if rca_ok else "; this scenario expects a suspect")
    else:
        rca_outcome = "CORRECT" if suspect in accepted else "WRONG"
        rca_ok = suspect in accepted and state in rules["expected_rca_states"]
        detail = f"suspect {suspect} ({state}); acceptable {accepted}; true cause ranked #{rank if rank else 'not at all'}" + ("" if state in rules["expected_rca_states"] else f"; state not in {rules['expected_rca_states']}")
    check("rca", rca_ok, detail)

    if "expect_stale_topology" in rules:
        check("topology_staleness", bool(outcome.topology_stale) == bool(rules["expect_stale_topology"]),
              f"topology stale={bool(outcome.topology_stale)} (expected {bool(rules['expect_stale_topology'])})")
    check("impact", bool(imp.get("observed_impact")) and bool(imp.get("affected_services")), f"{len(imp.get('observed_impact', []))} observed impact item(s) with evidence")

    affected, expected = set(imp.get("affected_services", [])), set(d["expected_affected_services"])
    metrics = {
        "time_basis": "simulated", "detection_latency_s": detect_s, "false_positive_anomalies": outcome.baseline_false_positives, "incidents": len(incidents),
        "alert_count_raw": raw, "alert_count_grouped": grouped, "alert_compression": round(raw / grouped, 2),
        "rca_outcome": rca_outcome, "rca_state": state, "rca_suspect": suspect, "rca_true_cause_rank": rank, "rca_correct": rca_outcome == "CORRECT",
        "priority": imp.get("priority"), "expected_priority": d["expected_priority"], "priority_match": imp.get("priority") == d["expected_priority"],
        "affected_recall": round(len(affected & expected) / len(expected), 3) if expected else None,
        "affected_precision": round(len(affected & expected) / len(affected), 3) if affected else None,
        "topology_stale": bool(outcome.topology_stale),
    }

    detection_ok = all(c["ok"] for c in checks)
    metrics.update(recovery_executed=False, recovery_verified=None, verification_state=None)
    return {"verdict": "PARTIAL" if detection_ok else "FAIL", "checks": checks, "metrics": metrics,
            "notes": "recovery was not executed (or not yet): detection-side checks " + ("passed" if detection_ok else "failed") + "; the verdict cannot be PASS without recovery verification"}


def with_recovery(scn: Scenario, detection: dict, verification) -> dict:
    """Final judgement = the recorded detection-phase checks + the recovery-verification check. PASS needs every check; PARTIAL when either half
    holds (detection side all OK, or recovery behaved as the scenario expects); FAIL when neither does."""
    checks = [dict(c) for c in detection["checks"]]
    want = scn.rules["expected_verification"] == "verified"
    checks.append({"check": "recovery_verification", "ok": verification.verified == want,
                   "detail": f"verification {verification.state}; this scenario expects {'a VERIFIED recovery' if want else 'recovery NOT to be verified (partial recovery / regression)'}"})
    detection_ok = all(c["ok"] for c in checks[:-1])
    verdict = "PASS" if all(c["ok"] for c in checks) else ("PARTIAL" if detection_ok or verification.verified == want else "FAIL")
    metrics = dict(detection["metrics"], recovery_executed=True, recovery_verified=verification.verified, verification_state=verification.state,
                   expected_verification=scn.rules["expected_verification"])
    notes = "; ".join(f"{c['check']}: {c['detail']}" for c in checks if not c["ok"]) or "all checks passed"
    return {"verdict": verdict, "checks": checks, "metrics": metrics, "notes": notes}
