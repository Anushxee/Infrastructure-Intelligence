"""Aggregate evaluation metrics, computed ONLY from the durable `evaluations` rows (latest evaluation per scenario). Nothing is estimated: a metric that
no run measured is reported as null with the reason, and denominators are always stated."""
from __future__ import annotations

import statistics
from collections import Counter

from ..scenarios import service as scn_svc

LATEST = ("SELECT DISTINCT ON (r.scenario_id) r.scenario_id, r.id AS run_id, r.status, r.execution_mode, r.incident_id, r.started_at, e.id AS evaluation_id, e.created_at, "
          "e.detection_seconds, e.correlation_seconds, e.rca_seconds, e.recovery_seconds, e.metrics, e.notes FROM evaluations e JOIN scenario_runs r ON r.id = e.scenario_run_id "
          "ORDER BY r.scenario_id, e.created_at DESC, e.id DESC")


def _versions() -> dict:
    import json
    from ii_shared import contracts
    d = contracts.shared_dir() / "constants"
    return {k: json.loads((d / f).read_text()).get("version") for k, f in (("rca", "rca.json"), ("impact", "impact.json"))} | {"similarity": "similarity-v1"}


def _rate(num: int, den: int):
    return {"numerator": num, "denominator": den, "rate": round(num / den, 4) if den else None}


def _dist(vals):
    vals = sorted(v for v in vals if v is not None)
    if not vals:
        return {"n": 0, "mean": None, "median": None, "p95": None, "max": None}
    p95 = vals[min(len(vals) - 1, int(round(0.95 * (len(vals) - 1))))]
    return {"n": len(vals), "mean": round(statistics.fmean(vals), 2), "median": round(statistics.median(vals), 2), "p95": p95, "max": vals[-1]}


def latest_rows(conn) -> list[dict]:
    return conn.execute(LATEST).fetchall()


def row_out(r: dict) -> dict:
    m = r["metrics"] or {}
    cat = scn_svc.catalog().get(r["scenario_id"])
    return {"scenario_id": r["scenario_id"], "name": cat.d["name"] if cat else None, "category": cat.d["category"] if cat else None, "run_id": str(r["run_id"]),
            "incident_id": str(r["incident_id"]) if r["incident_id"] else None, "execution_mode": r["execution_mode"], "verdict": m.get("verdict"),
            "rca_outcome": m.get("rca_outcome"), "rca_state": m.get("rca_state"), "rca_suspect": m.get("rca_suspect"), "rca_true_cause_rank": m.get("rca_true_cause_rank"),
            "priority": m.get("priority"), "expected_priority": m.get("expected_priority"), "priority_match": m.get("priority_match"),
            "verification_state": m.get("verification_state"), "recovery_verified": m.get("recovery_verified"), "expected_verification": m.get("expected_verification"),
            "detection_latency_s": m.get("detection_latency_s"), "correlation_latency_s": r["correlation_seconds"], "rca_latency_s": r["rca_seconds"], "recovery_s": r["recovery_seconds"],
            "alert_count_raw": m.get("alert_count_raw"), "alert_count_grouped": m.get("alert_count_grouped"), "alert_compression": m.get("alert_compression"),
            "false_positive_anomalies": m.get("false_positive_anomalies"), "affected_recall": m.get("affected_recall"), "affected_precision": m.get("affected_precision"),
            "stream": m.get("stream"), "failed_checks": [c["check"] for c in (m.get("checks") or []) if not c.get("ok")], "evaluated_at": r["created_at"].isoformat().replace("+00:00", "Z"),
            "notes": r["notes"]}


def summary(conn) -> dict:
    rows = [row_out(r) for r in latest_rows(conn)]
    catalog = scn_svc.catalog()
    done = {r["scenario_id"] for r in rows}
    all_runs = conn.execute("SELECT status, count(*) AS n FROM scenario_runs GROUP BY status").fetchall()
    verdicts = Counter(r["verdict"] for r in rows)
    not_exec = sorted(set(catalog) - done)
    n = len(rows)
    rca_n = sum(1 for r in rows if r["rca_outcome"])
    rca = Counter(r["rca_outcome"] for r in rows)
    expect_ver = [r for r in rows if r["expected_verification"] is not None]
    ver_ok = sum(1 for r in expect_ver if r["recovery_verified"] == (r["expected_verification"] == "verified"))
    streams = [r["stream"] for r in rows if r["stream"]]
    pri = [r for r in rows if r["priority_match"] is not None]
    pri_labels = ["HIGH", "MEDIUM", "LOW"]
    confusion = {e: {a: sum(1 for r in pri if r["expected_priority"] == e and r["priority"] == a) for a in pri_labels} for e in pri_labels}
    off_by_one = sum(1 for r in pri if r["priority"] != r["expected_priority"] and abs(pri_labels.index(r["priority"]) - pri_labels.index(r["expected_priority"])) == 1)
    by_mode = Counter(r["execution_mode"] for r in rows)
    by_cat: dict = {}
    for r in rows:
        c = by_cat.setdefault(r["category"], {"scenarios": 0, "PASS": 0, "PARTIAL": 0, "FAIL": 0, "rca_correct": 0})
        c["scenarios"] += 1; c[r["verdict"]] = c.get(r["verdict"], 0) + 1; c["rca_correct"] += r["rca_outcome"] == "CORRECT"
    return {
        "scope": {"catalog_scenarios": len(catalog), "evaluated": n, "not_executed": not_exec, "run_records_by_status": {x["status"]: x["n"] for x in all_runs},
                  "execution_mode": {"simulated": by_mode.get("simulated", 0), "physical": by_mode.get("physical", 0)},
                  "note": "Every evaluated run is SIMULATED/telemetry-driven: the scenario's signal model feeds the real detector, correlator, RCA and impact engines. No fault was physically injected."},
        "verdicts": {"PASS": verdicts.get("PASS", 0), "PARTIAL": verdicts.get("PARTIAL", 0), "FAIL": verdicts.get("FAIL", 0), "NOT_EXECUTED": len(not_exec)},
        "detection_latency_s": _dist([r["detection_latency_s"] for r in rows]),
        "correlation_latency_s": _dist([r["correlation_latency_s"] for r in rows]),
        "rca_latency_s": _dist([r["rca_latency_s"] for r in rows]),
        "recovery_s": _dist([r["recovery_s"] for r in rows]),
        "rca": {"accuracy": _rate(rca.get("CORRECT", 0), rca_n), "wrong": _rate(rca.get("WRONG", 0), rca_n), "abstained": _rate(rca.get("ABSTAINED", 0), rca_n),
                "precision_when_asserting": _rate(rca.get("CORRECT", 0), rca.get("CORRECT", 0) + rca.get("WRONG", 0)),
                "true_cause_in_top3": _rate(sum(1 for r in rows if r["rca_true_cause_rank"] and r["rca_true_cause_rank"] <= 3), rca_n)},
        "priority": {"accuracy": _rate(sum(1 for r in pri if r["priority_match"]), len(pri)), "off_by_one_level": off_by_one, "confusion_expected_by_actual": confusion},
        "recovery_verification": {"as_expected": _rate(ver_ok, len(expect_ver)), "verified": _rate(sum(1 for r in rows if r["recovery_verified"]), n),
                                  "note": "'as_expected' counts a correctly NOT-verified partial recovery (a partial-recovery scenario) as a success; 'verified' is the raw rate"},
        "alert_compression": {**_dist([r["alert_compression"] for r in rows]), "total_raw": sum(r["alert_count_raw"] or 0 for r in rows), "total_grouped": sum(r["alert_count_grouped"] or 0 for r in rows)},
        "false_positives": {"runs_with_pre_fault_anomalies": _rate(sum(1 for r in rows if (r["false_positive_anomalies"] or 0) > 0), n), "pre_fault_anomalies_total": sum(r["false_positive_anomalies"] or 0 for r in rows)},
        "false_negatives": {"runs_with_no_detection": _rate(sum(1 for r in rows if "detected" in r["failed_checks"]), n),
                            "affected_recall_mean": _dist([r["affected_recall"] for r in rows])["mean"], "affected_precision_mean": _dist([r["affected_precision"] for r in rows])["mean"]},
        "realtime": {"durable_stream": {"gapless_sequence": _rate(sum(1 for s in streams if s["gapless_sequence"]), len(streams)),
                                        "no_duplicate_event_ids": _rate(sum(1 for s in streams if s["duplicate_event_ids"] == 0), len(streams)),
                                        "catchup_consistent": _rate(sum(1 for s in streams if s["catchup_consistent"]), len(streams))},
                     "websocket_push_delivery": None,
                     "note": "Measured: the durable per-incident event stream that WebSocket clients catch up from (gapless, duplicate-free, catch-up == full read). WebSocket push delivery itself is NOT measured by the sweep; it is covered by the Stage 11/12 browser tests."},
        "by_category": by_cat,
        "versions": _versions(),
    }
