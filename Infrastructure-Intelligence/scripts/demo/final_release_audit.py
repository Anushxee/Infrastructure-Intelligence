#!/usr/bin/env python3
"""Run the non-destructive final release audit for Infrastructure Intelligence.

This checks repository contracts and runs the Stage 26-33 no-database regression
gates. It does NOT start containers, alter databases, inject faults, or claim a
live-stack pass. Docker/PostgreSQL/browser gates are reported separately.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

TEST_GATES = [
    ("stage26_compose", ["python3", "-m", "pytest", "tests/integration/test_compose_deployment.py", "-q"]),
    ("stage27_telemetry", ["python3", "-m", "pytest", "tests/integration/test_otel_bridge.py",
                           "tests/integration/test_compose_deployment.py", "tests/integration/test_telemetry.py",
                           "tests/integration/test_telemetry_sources.py", "-q", "-k",
                           "not probe_against_the_real_nimbus_frontend and not real_gateway_output_parses_and_surfaces_real_5xx"]),
    ("stage28_fault_campaign", ["python3", "-m", "pytest", "tests/integration/test_fault_campaign.py",
                                "tests/integration/test_otel_bridge.py", "-q"]),
    ("stage29_live_detection", ["python3", "-m", "pytest", "tests/integration/test_live_detection.py", "-q"]),
    ("stage30_live_rca", ["python3", "-m", "pytest", "tests/integration/test_live_rca.py",
                          "tests/integration/test_live_detection.py", "tests/integration/test_rca.py", "-q"]),
    ("stage31_recovery", ["python3", "-m", "pytest", "tests/integration/test_live_recovery_verifier.py", "-q"]),
    ("stage32_evaluation_integrity", ["python3", "-m", "pytest", "tests/integration/test_evaluation_audit.py", "-q"]),
    ("stage33_release_checks", ["python3", "-m", "pytest", "tests/integration/test_final_release_audit.py", "tests/integration/test_live_stack_check.py", "-q"]),
]

EXPECTED_MIGRATIONS = [
    "0001_incident_platform.sql",
    "0002_status_change_enforcement.sql",
    "0003_actions.sql",
    "0004_evidence_per_incident.sql",
    "0005_scenario_runs.sql",
    "0006_incident_memory.sql",
    "0007_security_state.sql",
    "0008_telemetry_samples.sql",
    "0009_live_detection_state.sql",
]

EXPECTED_SERVICE_IDS = {
    "ii-product-service", "ii-order-service", "ii-api-gateway",
    "taskflow-auth-service", "taskflow-task-service", "taskflow-api-gateway",
}


def check(name: str, passed: bool, detail: str = "") -> dict:
    return {"name": name, "status": "PASS" if passed else "FAIL", "detail": detail}


def static_checks() -> list[dict]:
    checks: list[dict] = []
    required = [
        "Dockerfile", "docker-compose.yml", "apps/nimbus-store/docker-compose.yml",
        "apps/taskflow-reference/docker-compose.yml", "scripts/otel/prometheus_bridge.py",
        "scripts/demo/fault_campaign.py", "scripts/demo/live_stack_check.py", "scripts/demo/verify_recovery.py",
        "scripts/demo/stack.sh", "scripts/test/create_evaluation_split.py",
        "scripts/test/audit_evaluation.py",
        "services/incident-platform/ii_platform/detection/live.py",
        "services/incident-platform/ii_platform/detection/live_rca.py",
        "database/migrations/0008_telemetry_samples.sql",
        "database/migrations/0009_live_detection_state.sql",
        "tests/integration/test_final_release_audit.py", "tests/integration/test_live_stack_check.py",
        "docs/SETUP.md", "docs/DEMO.md", "docs/COMPLETION_REPORT.md",
    ]
    missing = [item for item in required if not (ROOT / item).is_file()]
    checks.append(check("required_release_files", not missing, "missing: " + ", ".join(missing) if missing else f"{len(required)} files present"))

    migrations = sorted(p.name for p in (ROOT / "database/migrations").glob("*.sql"))
    checks.append(check("migration_chain_0001_to_0009", migrations == EXPECTED_MIGRATIONS,
                        "found: " + ", ".join(migrations)))

    try:
        import yaml
        compose_paths = ["docker-compose.yml", "apps/nimbus-store/docker-compose.yml",
                         "apps/taskflow-reference/docker-compose.yml"]
        configs = {path: yaml.safe_load((ROOT / path).read_text(encoding="utf-8")) for path in compose_paths}
        root_services = configs["docker-compose.yml"].get("services", {})
        nimbus_services = configs["apps/nimbus-store/docker-compose.yml"].get("services", {})
        taskflow_services = configs["apps/taskflow-reference/docker-compose.yml"].get("services", {})
        checks.append(check("root_compose_services",
                            {"api", "postgres", "redis", "otel-bridge"} <= set(root_services),
                            "found: " + ", ".join(root_services)))
        checks.append(check("nimbus_compose_services",
                            {"product-service", "order-service", "api-gateway"} <= set(nimbus_services),
                            "found: " + ", ".join(nimbus_services)))
        checks.append(check("taskflow_compose_services",
                            {"auth-service", "task-service", "api-gateway"} <= set(taskflow_services),
                            "found: " + ", ".join(taskflow_services)))
        root_network = configs["docker-compose.yml"].get("networks", {}).get("ii-platform", {})
        checks.append(check("shared_network_owner", root_network.get("name") == "ii-platform",
                            json.dumps(root_network, sort_keys=True)))
        for label, cfg in (("nimbus", configs["apps/nimbus-store/docker-compose.yml"]),
                           ("taskflow", configs["apps/taskflow-reference/docker-compose.yml"])):
            external = cfg.get("networks", {}).get("ii-platform", {}).get("external") is True
            checks.append(check(f"{label}_uses_external_platform_network", external, str(external)))
        api_env = root_services.get("api", {}).get("environment", {})
        checks.append(check("live_workers_wired_into_compose",
                            "II_LIVE_DETECTION_ENABLED" in api_env and "II_LIVE_RCA_ENABLED" in api_env
                            and "II_LIVE_DETECTION_INTERVAL_S" in api_env and "II_LIVE_RCA_INTERVAL_S" in api_env,
                            "detection and RCA enable/interval variables are passed to the API container"))
    except Exception as exc:
        checks.append(check("compose_yaml_parse", False, f"{type(exc).__name__}: {exc}"))

    bridge = (ROOT / "scripts/otel/prometheus_bridge.py").read_text(encoding="utf-8")
    campaign = (ROOT / "scripts/demo/fault_campaign.py").read_text(encoding="utf-8")
    bridge_ids = set(re.findall(r'\("(ii-[a-z0-9-]+|taskflow-[a-z0-9-]+)",\s*"http', bridge))
    campaign_ids = set(re.findall(r'Target\("(ii-[a-z0-9-]+|taskflow-[a-z0-9-]+)",', campaign))
    checks.append(check("six_service_telemetry_and_fault_coverage",
                        bridge_ids == EXPECTED_SERVICE_IDS and campaign_ids == EXPECTED_SERVICE_IDS,
                        f"bridge={len(bridge_ids)}/6, campaign={len(campaign_ids)}/6"))

    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    checks.append(check("environment_template_has_live_worker_and_fault_controls",
                        all(k in env_example for k in ("II_HTTP_FAULTS_ENABLED=", "II_HTTP_FAULT_TOKEN=",
                                                       "II_LIVE_DETECTION_ENABLED=", "II_LIVE_RCA_ENABLED=")),
                        "required opt-in controls documented"))
    tracked_env = subprocess.run(["git", "ls-files", ".env"], cwd=ROOT, text=True, capture_output=True)
    checks.append(check("no_real_env_file_tracked", tracked_env.returncode == 0 and not tracked_env.stdout.strip(),
                        "git does not track project-root .env"))

    git_status = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, text=True, capture_output=True)
    checks.append(check("working_tree_clean", git_status.returncode == 0 and not git_status.stdout.strip(),
                        "clean" if git_status.returncode == 0 and not git_status.stdout.strip()
                        else git_status.stdout.strip() or git_status.stderr.strip()))
    return checks


def run_gate(name: str, command: list[str], timeout: int = 240) -> dict:
    try:
        proc = subprocess.run(command, cwd=ROOT, text=True, capture_output=True, timeout=timeout)
        ansi = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
        stdout = ansi.sub("", proc.stdout).strip()
        stderr = ansi.sub("", proc.stderr).strip()
        summary = next((line.strip() for line in reversed(stdout.splitlines())
                        if re.search(r"\b\d+ passed\b|\b\d+ failed\b|\berrors during collection\b", line)), "")
        output = stdout if proc.returncode == 0 else (stdout + "\n" + stderr).strip()
        return {"name": name, "status": "PASS" if proc.returncode == 0 else "FAIL",
                "returncode": proc.returncode, "summary": summary, "output_tail": output[-1800:]}
    except subprocess.TimeoutExpired:
        return {"name": name, "status": "FAIL", "returncode": 124, "summary": "timed out",
                "output_tail": f"gate exceeded {timeout}s"}
    except Exception as exc:
        return {"name": name, "status": "FAIL", "returncode": 1, "summary": type(exc).__name__,
                "output_tail": str(exc)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-tests", action="store_true", help="run static checks only")
    parser.add_argument("--out", default="build/final-release-audit.json", help="JSON report path")
    args = parser.parse_args(argv)

    static = static_checks()
    gates = [] if args.skip_tests else [run_gate(name, command) for name, command in TEST_GATES]
    docker = shutil.which("docker")
    try:
        import psycopg  # noqa: F401
        has_psycopg = True
    except Exception:
        has_psycopg = False
    external = {
        "docker_cli_available": bool(docker),
        "psycopg_driver_available": has_psycopg,
        "live_docker_compose": "NOT_RUN_BY_THIS_AUDIT",
        "postgresql_migration_and_integration": "NOT_RUN_BY_THIS_AUDIT",
        "browser_end_to_end": "NOT_RUN_BY_THIS_AUDIT",
    }
    static_ok = all(item["status"] == "PASS" for item in static)
    gates_ok = all(item["status"] == "PASS" for item in gates)
    report = {
        "stage": 33,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "scope": "non-destructive static contracts and Stage 26-33 no-database regression gates",
        "result": "PASS" if static_ok and gates_ok else "FAIL",
        "static_checks": static,
        "test_gates": gates,
        "external_gates": external,
        "limitations": [
            "A PASS does not establish that Docker images build or containers start.",
            "PostgreSQL migrations, worker loops, and database-backed integration tests require a local PostgreSQL/psycopg environment.",
            "Browser UI end-to-end checks require the configured browser test environment.",
            "The six-service fault campaign must be run against the user's live stack to establish physical fault-to-telemetry behaviour.",
        ],
    }
    out = ROOT / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Stage 33 release audit: {report['result']}")
    for item in static:
        print(f"[{item['status']}] {item['name']}: {item['detail']}")
    for item in gates:
        print(f"[{item['status']}] {item['name']}: {item.get('summary', '')}")
    print(f"[INFO] Docker CLI: {'available' if docker else 'not available'}; psycopg: {'available' if has_psycopg else 'not available'}")
    print(f"Report: {out.relative_to(ROOT) if out.is_relative_to(ROOT) else out}")
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
