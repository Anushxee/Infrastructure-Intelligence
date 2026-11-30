.PHONY: nimbus-integration nimbus-check test-nimbus-contract test test-contract test-gate0 test-stage1 stack-up stack-down stack-status test-stage26 test-stage27 test-stage27-db fault-campaign test-stage28 test-stage30 test-stage30-db live-stack-check release-audit test-stage33 port-check test-stage34
test:            ## full suite
	python3 -m pytest tests -q
test-contract:
	python3 -m pytest tests/contract -q
test-gate0:      ## MVP baseline replay (no Docker needed)
	python3 -m pytest tests/end_to_end/test_gate0_baseline.py tests/integration/test_mvp_repairs.py -q
test-stage1:
	python3 -m pytest tests/contract tests/integration/test_topology_normalizer.py tests/integration/test_topology_graph.py -q
test-stage2:
	python3 -m pytest tests/integration/test_telemetry.py tests/integration/test_telemetry_sources.py -q
test-stage3:
	python3 -m pytest tests/integration/test_baseline_anomaly.py -q
golden:          ## regenerate golden artifacts (review the diff!)
	python3 scripts/test/regen_golden.py
migrate:         ## apply DB migrations to DATABASE_URL
	python3 scripts/setup/migrate.py
test-stage4:     ## needs PostgreSQL (see .env.example)
	II_REQUIRE_DB=1 python3 -m pytest tests/integration/test_platform_migrations.py tests/integration/test_incident_state_machine.py tests/integration/test_incident_service.py tests/integration/test_ingestion_gate_a.py -q
gate-a:
	II_REQUIRE_DB=1 python3 -m pytest tests/integration/test_ingestion_gate_a.py -q -k GATE_A
api:             ## run the API (needs DATABASE_URL and II_API_TOKENS, see .env.example)
	PYTHONPATH=shared/python:services/incident-platform:services/intelligence-engine python3 -m uvicorn --factory ii_platform.api.app:create_app --port 8000
openapi:         ## regenerate docs/contracts/openapi.json (review the diff)
	python3 scripts/test/regen_openapi.py
test-stage5:     ## needs PostgreSQL
	II_REQUIRE_DB=1 python3 -m pytest tests/integration/test_api_core.py tests/integration/test_api_collab.py -q
test-stage6:     ## needs PostgreSQL
	II_REQUIRE_DB=1 python3 -m pytest tests/integration/test_correlation.py tests/integration/test_correlation_platform.py -q
test-stage7:     ## needs PostgreSQL
	II_REQUIRE_DB=1 python3 -m pytest tests/integration/test_evidence.py tests/integration/test_evidence_platform.py tests/contract -q
test-d27:        ## needs PostgreSQL
	II_REQUIRE_DB=1 python3 -m pytest tests/integration/test_d27_backward_transitions.py tests/integration/test_incident_state_machine.py tests/integration/test_incident_service.py tests/contract -q
test-stage8:     ## needs PostgreSQL (RCA engine + RCA_RESULT ingestion + GATE C)
	II_REQUIRE_DB=1 python3 -m pytest tests/integration/test_rca.py tests/integration/test_rca_platform.py tests/contract -q
gate-c:          ## GATE C: real detector -> correlator -> evidence -> RCA -> API (needs PostgreSQL)
	II_REQUIRE_DB=1 python3 -m pytest tests/integration/test_rca_platform.py -k GATE_C -v
test-stage9:     ## needs PostgreSQL (impact engine + IMPACT_RESULT ingestion + GATE D)
	II_REQUIRE_DB=1 python3 -m pytest tests/integration/test_impact.py tests/integration/test_impact_platform.py tests/contract -q
test-stage10:    ## needs PostgreSQL + Playwright/Chromium for the browser tests (II_REQUIRE_BROWSER=1 makes a missing browser a failure)
	II_REQUIRE_DB=1 python3 -m pytest tests/integration/test_ui.py -q
test-stage11:    ## needs PostgreSQL + redis-server (+ Playwright for the two-browser tests)
	II_REQUIRE_DB=1 python3 -m pytest tests/integration/test_realtime.py -q
test-stage12:    ## needs PostgreSQL + redis-server + Playwright (GATE G)
	II_REQUIRE_DB=1 python3 -m pytest tests/integration/test_reconnect.py -q
test-stage13:    ## actions + runbooks + safety (needs PostgreSQL + Playwright)
	II_REQUIRE_DB=1 python3 -m pytest tests/integration/test_actions.py tests/integration/test_runbooks.py tests/integration/test_actions_ui.py -q
test-stage14:    ## scenario contracts + engine + run API (needs PostgreSQL); Gate E also needs Playwright
	II_REQUIRE_DB=1 python3 -m pytest tests/scenarios tests/integration/test_scenario_runs.py -q
gate-e:          ## GATE E: a real scenario travels from injection to the Incident Room with no manual data editing
	II_REQUIRE_DB=1 II_REQUIRE_BROWSER=1 python3 -m pytest tests/integration/test_scenario_gates.py -k GATE_E -v
gate-h:          ## GATE H: all 50 scenarios through the same architecture, >= 5 PASS, golden regression (about 3 min)
	II_REQUIRE_DB=1 python3 -m pytest tests/integration/test_scenario_gates.py -k "not GATE_E" -v
test-stage15:    ## recovery evidence + RESOLVED gating (needs PostgreSQL)
	II_REQUIRE_DB=1 python3 -m pytest tests/integration/test_recovery_gate_f.py tests/integration/test_incident_service.py tests/integration/test_d27_backward_transitions.py -q
gate-f:          ## GATE F: recovery evidence is sufficient before RESOLVED (verified -> resolvable; partial/F50 -> never)
	II_REQUIRE_DB=1 python3 -m pytest tests/integration/test_recovery_gate_f.py -v
test-stage16:    ## replay from durable events (needs PostgreSQL + Playwright)
	II_REQUIRE_DB=1 II_REQUIRE_BROWSER=1 python3 -m pytest tests/integration/test_replay.py tests/integration/test_ui.py -k replay -q
test-stage17:    ## postmortem + morning handoff (needs PostgreSQL + Playwright)
	II_REQUIRE_DB=1 II_REQUIRE_BROWSER=1 python3 -m pytest tests/integration/test_postmortem.py tests/integration/test_ui.py -k "postmortem or handoff" -q
test-stage18:    ## evidence-grounded investigator (needs PostgreSQL + Playwright)
	II_REQUIRE_DB=1 II_REQUIRE_BROWSER=1 python3 -m pytest tests/integration/test_investigator.py tests/integration/test_ui.py -k "investigator" -q
test-stage19:    ## incident memory + similarity (needs PostgreSQL)
	II_REQUIRE_DB=1 python3 -m pytest tests/integration/test_incident_memory.py tests/integration/test_investigator.py -q
scenario-sweep:  ## run all 50 through the real API and rewrite docs/scenarios/STATUS.md (add ARGS=--update-golden to refresh the golden file)
	python3 scripts/test/scenario_sweep.py $(ARGS)
gate-g:          ## GATE G: reconnect restores exact server state without missing/duplicate events
	II_REQUIRE_DB=1 python3 -m pytest tests/integration/test_reconnect.py -k "GATE_G or stage12_scenario or every_possible_cursor or storm" -v
ui:              ## demo: API + Incident Room UI on :8000 (then run scripts/demo/seed_incident_room.py)
	scripts/demo/run_ui_server.sh
gate-d:          ## GATE D: anomaly -> correlation -> RCA -> impact in ONE incident (needs PostgreSQL)
	II_REQUIRE_DB=1 python3 -m pytest tests/integration/test_impact_platform.py -k GATE_D -v
gate-b:          ## live: real server + real pipeline events (needs local PostgreSQL)
	scripts/demo/gate_b_live.sh

test-stage20:    ## evaluation engine: probes, aggregates, runner, UI (needs PostgreSQL + Playwright)
	II_REQUIRE_DB=1 II_REQUIRE_BROWSER=1 python3 -m pytest tests/integration/test_evaluation.py -q

eval:    ## run all 50 scenarios through the real API and write build/eval.json (needs PostgreSQL)
	II_REQUIRE_DB=1 python3 scripts/test/run_evaluation.py --out build/eval.json

test-stage21:    ## security, hardening, traceability, validators, scenario-contract negatives (needs PostgreSQL)
	II_REQUIRE_DB=1 python3 -m pytest tests/security tests/test_traceability.py tests/integration/test_hardening.py tests/integration/test_validators_negative.py tests/scenarios/test_scenario_contract_negative.py -q

coverage:    ## statement coverage of the whole suite -> build/coverage.txt (needs PostgreSQL + Playwright + redis-server; ~20 min)
	pip install -q --break-system-packages coverage
	mkdir -p build
	printf '[run]\nsource = services/incident-platform/ii_platform, services/intelligence-engine/ii_intel, services/intelligence-engine/ii_scenarios, shared/python/ii_shared\nconcurrency = thread\ndata_file = build/.coverage\n' > build/covrc
	II_REQUIRE_DB=1 II_REQUIRE_BROWSER=1 python3 -m coverage run --rcfile=build/covrc -m pytest tests -q
	python3 -m coverage report --rcfile=build/covrc --skip-empty -m | tee build/coverage.txt

test-stage22:    ## rate limiting, request signing, replay protection, size limits, security events (needs PostgreSQL)
	II_REQUIRE_DB=1 python3 -m pytest tests/security -q

test-stage23:    ## UI views, responsive layout, themes, accessibility (needs PostgreSQL + Chromium)
	II_REQUIRE_DB=1 II_REQUIRE_BROWSER=1 python3 -m pytest tests/integration/test_ui_views.py tests/integration/test_ui.py tests/integration/test_api_core.py -q

setup:           ## clean-machine setup: venv, packages, .env, PostgreSQL, migrations (scripts/setup/bootstrap.sh --help for options)
	scripts/setup/bootstrap.sh
doctor:          ## check prerequisites, change nothing
	scripts/setup/bootstrap.sh --check
demo:            ## automated end-to-end demo on a private throw-away database (needs PostgreSQL)
	python3 scripts/demo/demo.py
demo-serve:      ## same, then keep the server up so you can browse the UI (Ctrl-C stops and cleans up)
	python3 scripts/demo/demo.py --serve
help:            ## list targets
	@grep -E '^[a-zA-Z0-9_-]+:.*##' $(MAKEFILE_LIST) | sed -E 's/:[^#]*## */\t/' | sort
test-stage24:    ## docs, setup script and automated demo (needs PostgreSQL)
	II_REQUIRE_DB=1 python3 -m pytest tests/integration/test_docs_demo.py -q

port-check:       ## check all isolated host ports are free before first startup
	python3 scripts/demo/check_host_ports.py

stack-up:        ## build/start Incident Platform, Nimbus Store and TaskFlow Compose projects
	scripts/demo/stack.sh up
stack-down:      ## stop all three Compose projects in reverse dependency order (keeps volumes)
	scripts/demo/stack.sh down
stack-status:    ## show Compose status for all three projects
	scripts/demo/stack.sh status

test-stage26:    ## unified Compose deployment contract (no Docker daemon required)
	python3 -m pytest tests/integration/test_compose_deployment.py -q


test-stage27:    ## OTLP bridge parsing, mapping, payload contract and deployment wiring
	python3 -m pytest tests/integration/test_otel_bridge.py tests/integration/test_compose_deployment.py tests/integration/test_telemetry.py tests/integration/test_telemetry_sources.py -q -k "not probe_against_the_real_nimbus_frontend and not real_gateway_output_parses_and_surfaces_real_5xx"

test-stage27-db:    ## PostgreSQL migration chain and durable telemetry table (needs PostgreSQL + psycopg)
	II_REQUIRE_DB=1 python3 -m pytest tests/integration/test_platform_migrations.py -q

fault-campaign: ## inject bounded HTTP 503 faults into all six demo services and verify persisted telemetry
	python3 scripts/demo/fault_campaign.py

test-stage28: ## fault campaign orchestration, safety and telemetry verification tests
	python3 -m pytest tests/integration/test_fault_campaign.py tests/integration/test_otel_bridge.py -q


test-stage29: ## durable live anomaly detection, incident emission, and evidence tests (pure tests do not need PostgreSQL)
	python3 -m pytest tests/integration/test_live_detection.py -q


test-stage30: ## live correlation and RCA unit/contract regression tests
	python3 -m pytest tests/integration/test_live_rca.py tests/integration/test_live_detection.py tests/integration/test_rca.py -q

test-stage30-db: ## full database-backed RCA ingestion regression gate (requires PostgreSQL test fixture)
	II_REQUIRE_DB=1 python3 -m pytest tests/integration/test_rca_platform.py -q


verify-recovery: ## collect live health + persisted telemetry evidence for an incident in RECOVERY_VERIFY
	python3 scripts/demo/verify_recovery.py $(INCIDENT_ID)

test-stage31: ## run live recovery-verifier contract tests
	python3 -m pytest tests/integration/test_live_recovery_verifier.py -q

split-eval: ## create deterministic category-stratified prospective evaluation split manifest
	python3 scripts/test/create_evaluation_split.py --out build/evaluation-split.json

audit-eval: ## audit a persisted build/eval.json for denominator integrity and claim limitations
	python3 scripts/test/audit_evaluation.py build/eval.json --out build/evaluation-audit.md

test-stage32: ## evaluation integrity, split reproducibility and reporting safeguards
	python3 -m pytest tests/integration/test_evaluation_audit.py -q


live-stack-check: ## read-only check of Docker projects, six app health/metrics endpoints and persisted telemetry
	python3 scripts/demo/live_stack_check.py

release-audit: ## non-destructive Stage 33 audit: static deployment contracts + Stage 26-32 no-DB test gates
	python3 scripts/demo/final_release_audit.py

test-stage33: ## final release audit structural regression tests
	python3 -m pytest tests/integration/test_final_release_audit.py tests/integration/test_live_stack_check.py -q


test-stage34: ## configurable isolated host ports, preflight availability and runtime URL mapping
	python3 -m pytest tests/integration/test_port_isolation.py tests/integration/test_compose_deployment.py tests/integration/test_live_stack_check.py -q


test-nimbus-contract: ## static regression contracts for Nimbus container names, DB alias and gateway proxy order
	python3 -m pytest tests/integration/test_nimbus_store_contract.py -q

nimbus-check: test-nimbus-contract ## non-destructive live Nimbus health and safe invalid-order regression check
	python3 scripts/nimbus/nimbus_check.py

nimbus-integration: test-nimbus-contract ## destructive-behavior tests on a disposable isolated Nimbus stack; never uses live nimbus-store data
	python3 -m pytest tests/integration/test_nimbus_integration_runner.py -q
	python3 scripts/nimbus/nimbus_integration.py
