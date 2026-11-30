# Infrastructure Intelligence

An incident-intelligence platform for a small microservice system. It watches telemetry, **detects** anomalies, **correlates** them into one incident, ranks **root-cause hypotheses** with evidence, estimates **impact** (observed and predicted kept separate), sets a **priority** with a response deadline, and guides a human through **response, verified recovery, replay, postmortem and handoff**. A deterministic, evidence-grounded **investigator** answers questions and never executes anything.

It is a controlled local lab, not production software. Read [What is real and what is simulated](#what-is-real-and-what-is-simulated) before you rely on any number.

| | |
|---|---|
| **Try it in minutes** | `scripts/setup/bootstrap.sh && source .venv/bin/activate && make demo` |
| **Step-by-step setup** | [docs/SETUP.md](docs/SETUP.md) |
| **Guided demo (UI + script)** | [docs/DEMO.md](docs/DEMO.md) |
| **Something broke** | [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) |
| **How it works** | [docs/architecture/OVERVIEW.md](docs/architecture/OVERVIEW.md) |
| **API** | [docs/API.md](docs/API.md), [docs/contracts/openapi.json](docs/contracts/openapi.json), live docs at `/docs` when the API runs |
| **Evidence it works (and where it does not)** | [docs/evaluation/README.md](docs/evaluation/README.md), [docs/scenarios/STATUS.md](docs/scenarios/STATUS.md), [docs/testing/README.md](docs/testing/README.md) |
| **Security** | [docs/security/README.md](docs/security/README.md) |
| **Final release audit** | [Stage 33 audit and live verification checklist](docs/implementation/STAGE_33_FINAL_RELEASE_AUDIT.md) |
| **Final completion report (23 points, with evidence)** | [docs/COMPLETION_REPORT.md](docs/COMPLETION_REPORT.md) |
| **Every design decision** | [docs/architecture/DECISIONS.md](docs/architecture/DECISIONS.md) |

Everything uses **free** components only: Python, PostgreSQL, optional Redis, optional Chromium for browser tests. There is no paid service and no LLM or API key.

## Quick start

```bash
git clone <this repo> && cd infrastructure-intelligence
scripts/setup/bootstrap.sh              # venv, packages, .env, PostgreSQL, migrations  (--help for options)
source .venv/bin/activate
make demo                               # automated end-to-end run, ~10 seconds, 25 checks
make ui                                 # API + web UI at http://127.0.0.1:8000/ui
```

Then open the UI, paste a token in **Settings** (the dev tokens are printed by [docs/DEMO.md](docs/DEMO.md)), and start a scenario from **Scenarios**.

## What you get

| View in the web UI | What it answers |
|---|---|
| **Overview** | How many incidents are active, by priority; which are overdue; which services are hot; recent incidents |
| **Incidents / Incident Room** | One incident: priority, response countdown (turns red when overdue), affected vs correlated vs unaffected services, ranked hypotheses with inspectable evidence, observed vs predicted impact, missing evidence, runbook, approved actions, comments, tasks, investigator |
| **Topology** | The dependency graph with symptomatic services and the primary suspect highlighted from real incidents |
| **Scenarios / Scenario run** | The 50-scenario catalog; start a run (admin), watch it, recover it, read its verdict |
| **Replay / Postmortem** | The incident rebuilt frame by frame from its durable event log; a facts-only postmortem with Markdown export |
| **Evaluation** | Measured latency, RCA accuracy and priority accuracy over the scenarios, with denominators |
| **Handoff** | What the next shift must pick up |
| **Settings** | API token, light / charcoal-dark theme |

## Architecture in one picture

```mermaid
flowchart LR
  subgraph Sources
    T[Telemetry<br/>real Nimbus probes or<br/>scenario signal model]
  end
  T --> D[Detector<br/>z-score baselines] --> C[Correlator<br/>topology-aware] --> E[Evidence graph] --> R[RCA engine<br/>rca-v2] --> I[Impact engine<br/>impact-v1]
  I -->|EventEnvelope| API[Incident Platform API<br/>FastAPI + RBAC + rate limits + signing]
  API --> PG[(PostgreSQL<br/>source of truth)]
  PG -->|ordered events| WS[WebSocket]
  API -. wake-up only .-> RD[(Redis, optional)]
  RD -.-> WS
  WS --> UI[Incident Room UI]
  API --> UI
  API --> INV[Investigator<br/>deterministic, cites evidence]
```

PostgreSQL is the only source of truth. Redis, when present, only wakes WebSocket readers; without it they poll. Details: [docs/architecture/OVERVIEW.md](docs/architecture/OVERVIEW.md).

## ML, Fault Lab and live topology controls

- **Isolation Forest training requires an explicitly approved healthy-baseline window.** An administrator approves a five-dimensional service/metric/unit/labels/source interval through `POST /api/ml/baselines`; the approval records its rationale and provenance. Unapproved telemetry is excluded from model training. The ML workspace displays the baseline provenance attached to the trained model. See [the healthy-baseline and repair guide](docs/HEALTHY_BASELINE_AND_REPAIR_GUIDE.md).
- **Fault Lab experiment records are durable.** PostgreSQL stores run state, traffic counters and recovery evidence. Cross-worker advisory locks prevent duplicate workers, and startup reconciliation handles interrupted experiments. Real fault injection remains disabled by default and is restricted to an isolated development/staging environment.
- **Live RCA can use observed topology.** Start the optional discovery agent with `docker compose --profile discovery up -d discovery-agent`; it writes snapshots to the shared output directory mounted read-only into the API. Stale or missing snapshots are reported as unavailable rather than replaced with fixtures.

These source paths have selected regression coverage. PostgreSQL migration/runtime, Docker physical-fault and browser end-to-end checks still need to be run in the local deployment environment; see [the current test report](docs/TEST_EXECUTION_REPORT.md).

## What is real and what is simulated

* **Real:** the detector, correlator, evidence graph, RCA, impact and priority engines, the incident state machine, recovery gating, replay, postmortem, security controls, and the database. They run on every scenario exactly as they would on live telemetry.
* **Simulated:** the 50 scenarios inject faults through a **signal model**, not into live containers. Run results say `execution mode: simulated`. 8 of the 13 catalogued services have no real container. The MVP Nimbus Store app (`apps/nimbus-store`) is the real target the topology was recorded from.
* **Never used as a signal:** a scenario's ground truth (`expected_signal_chain`, expected suspect, expected priority) is used only after a run to *score* the platform.
* **Measured, with limits** ([docs/evaluation/README.md](docs/evaluation/README.md)): over 50 scenarios, 38 PASS, 12 PARTIAL, 0 FAIL; the right root cause ranked first in 37/50; priority matched in 23/50 and every miss is an over-call. The RCA weights were tuned on these same 50 scenarios, so those figures are in-sample and are **not** a generalisation claim.
* **Not covered:** production authentication (bearer tokens, no OIDC/expiry), live remediation by default (actions run in `dry_run`), multi-region, high availability. WebSocket push latency is not measured by the evaluation sweep.

## Repository map

```
services/incident-platform/   FastAPI app, database access, security, replay, postmortem, investigator  (ii_platform)
services/intelligence-engine/ detector, correlator, evidence, RCA, impact, scenario engine
shared/                       contracts (JSON Schema), constants (weights, thresholds, state machine), Python helpers
scenarios/                    world model + the 50 scenario contracts
database/migrations/          0001 ... 0009 (applied in order, recorded)
frontend/incident-room/       dependency-free web UI (served at /ui, strict CSP)
apps/nimbus-store/            the MVP target application (preserved)
scripts/{setup,demo,test}/    bootstrap, demo, evaluation / sweep / regeneration tools
tests/                        ~1,550 tests: contract, integration, security, hardening, browser, scenario, traceability
docs/                         setup, demo, architecture, API, security, evaluation, decisions
```

## Everyday commands

| Command | Does |
|---|---|
| `make demo` / `make demo-serve` | Automated demo on a private throw-away database (the second keeps it up so you can browse the UI) |
| `make ui` | API + UI on :8000 against the dev database |
| `make test` | Full suite (needs PostgreSQL; browser tests need Chromium; set `II_REQUIRE_DB=1 II_REQUIRE_BROWSER=1` to make a missing dependency a failure instead of a skip) |
| `make eval` | Run all 50 scenarios through the real API and write `build/eval.json` |
| `make doctor` | Check prerequisites without changing anything |
| `make help` | Every target with a one-line description |

## Free-tier rule

Only free tools are used. If a future step needed anything paid (a hosted LLM, a cloud database, a commercial service), it must stop and get explicit human approval first. The investigator is rule-based precisely so no key is needed.

## Run the complete local Compose stack (Stage 26)

The root Compose project provides the Incident Platform API, its PostgreSQL database, Redis, and the shared `ii-platform` network used by the separate Nimbus Store and TaskFlow demo stacks. First create the local environment file, then start all three projects in dependency order:

```bash
cp .env.example .env
make stack-up
make stack-status
```

Open the Incident Room at `http://127.0.0.1:18000/ui/`, Nimbus Store at `http://127.0.0.1:13000/`, and TaskFlow at `http://127.0.0.1:13010/`. Stop the projects without deleting their database volumes using `make stack-down`. See [Stage 26 deployment notes](docs/implementation/STAGE_26_UNIFIED_COMPOSE_DEPLOYMENT.md).


### Live application telemetry (Stage 27)

The integrated Docker stack includes a lightweight Prometheus-to-OTLP/JSON bridge. It scrapes the six Nimbus Store and TaskFlow service `/metrics` endpoints and sends validated samples to the Incident Platform, where PostgreSQL stores them idempotently. Configure `II_OTEL_TOKEN` to match the service-role token in `II_API_TOKENS`. See [the telemetry contract](docs/contracts/telemetry.md) and [setup guide](docs/SETUP.md).


### Real HTTP fault campaign (Stage 28)

The optional `make fault-campaign` command injects a bounded HTTP 503 failure into each of the six Nimbus Store and TaskFlow services, sends harmless root-path requests, verifies each service's exported error-rate metric, and waits for the corresponding post-fault sample to be persisted by the Incident Platform. Fault injection is disabled by default; enable it only for an isolated local lab with `II_HTTP_FAULTS_ENABLED=1` and a random `II_HTTP_FAULT_TOKEN` of at least 24 characters in `.env`, then recreate the stack with `make stack-up`. See [Stage 28 campaign notes](docs/implementation/STAGE_28_REAL_FAULT_CAMPAIGN.md).

### Real fault injection from the dashboard

The **Fault Lab** (`/ui/#/faults`) is separate from the 50 simulated scenario catalog. It applies a real, bounded fault inside one selected Nimbus Store application container: request latency, HTTP 5xx responses, connection resets, or a one-worker CPU stress test. The platform sends approximately two read-only GET requests per second during the experiment, and the Prometheus bridge scrapes actual service latency, error/connection rates, cgroup CPU and memory telemetry every five seconds. The dashboard shows target health, fault expiry, request outcomes, persisted telemetry, live detector episodes and any incident created by the observed detector. Isolation Forest inference can be launched after new observations arrive.

This dashboard control is admin-only, explicitly opt-in, blocked when `II_FAULT_INJECTION_ENV=production`, restricted to three fixed Nimbus containers, allows one active experiment at a time, and caps each run at 60 seconds. Each service independently expires the fault and terminates its CPU worker; an operator can stop it early. It does not mount the Docker socket, accept shell commands, target databases/Redis/TaskFlow, or mutate business data. **Use only in an isolated local development/staging stack; these safeguards do not make production fault injection safe.** Configure it with `python3 scripts/setup/configure_fault_injection.py`, then rebuild with `make stack-up`. Full controls and API details: [Real fault injection guide](docs/REAL_FAULT_INJECTION.md).

### Live anomaly detection (Stage 29)

The Incident Platform runs a PostgreSQL-backed detector worker by default. It evaluates persisted **observed** application/infrastructure/probe/derived samples (simulation is excluded), using the existing Z-score baseline and confirmation settings. Confirmed anomalies are sent through the platform's durable event-ingestion path, which creates or attaches an incident and stores the cited metric/anomaly evidence. Episode baselines and active state survive API restarts; missing telemetry does not count as recovery. Inspect the worker with authenticated `GET /api/detection/status`. Set `II_LIVE_DETECTION_ENABLED=false` to disable it. See [Stage 29 implementation notes](docs/implementation/STAGE_29_LIVE_ANOMALY_DETECTION.md).

### Live correlation and RCA (Stage 30)

Open incidents created from observed telemetry are now picked up by a background correlation/RCA worker. It publishes a contract-valid `CORRELATION_RESULT`, reconstructs the incident's persisted metric/anomaly evidence graph, and runs the existing deterministic RCA engine. Evidence events are emitted before `RCA_RESULT`, using deterministic IDs so retries after partial failure are idempotent. The worker excludes closed incidents and uses a PostgreSQL advisory lock to prevent concurrent replicas from duplicating work. **It deliberately reports topology unavailable until a fresh discovered topology snapshot is integrated; the design-time catalog is not mislabeled as observed runtime topology, and the RCA engine must not claim `CONFIDENT` without that evidence.** Configure with `II_LIVE_RCA_ENABLED` and `II_LIVE_RCA_INTERVAL_S`. See [Stage 30 implementation notes](docs/implementation/STAGE_30_LIVE_CORRELATION_RCA.md).

### Stage 31 — live recovery verification

Once an incident is in `RECOVERY_VERIFY`, collect objective health and persisted telemetry evidence with `make verify-recovery INCIDENT_ID=<uuid>`. The verifier records `RECOVERY_EVIDENCE` but never resolves an incident; resolution remains a separate evidence-gated state transition. See `docs/implementation/STAGE_31_VERIFIED_RECOVERY.md`.


### Evaluation integrity (Stage 32)

Use `make split-eval` to create a deterministic category-stratified prospective split manifest, and `make audit-eval` after `make eval` to check denominator integrity and reporting limitations. A split generated after prior outcome inspection is retrospective, not a blind holdout. See `docs/evaluation/STAGE_32_INDEPENDENT_AUDIT.md`.


### Isolated local ports (Stage 34)

The Docker deployment publishes services on configurable loopback-only ports to avoid common development ports such as 8000, 8001, 5432 and 5433. Defaults: Incident Room/API `18000`, platform PostgreSQL `15434`, platform Redis `16380`, Nimbus PostgreSQL `15432` / frontend `13000` / gateway `18080`, and TaskFlow PostgreSQL `15433` / Redis `16381` / auth `18001` / task `18002` / gateway `18010` / frontend `13010`. All host ports can be changed in `.env`. Run `make port-check` before first startup.

## Teacher demo additions

The Incident Room navigation is feature-oriented; the former 34-stage catalogue is not exposed in the main navigation. Backend stages, modules, tests and documentation are preserved.

- **Isolation Forest** is a separate backend ML detector (distinct from the live rule/Z-score detector). Open **ML Detection**, train the model, then run detection. It reads persisted `telemetry_samples` and excludes `source='simulation'`. It requires at least 12 valid observations in an individual service/metric series. No random/demo predictions are created. API endpoints: `GET /api/ml/isolation-forest/status`, `POST /api/ml/isolation-forest/train`, and `POST /api/ml/isolation-forest/detect`.


## Product workspaces

The primary navigation is feature-oriented rather than a development-stage catalogue:

- **Overview** — persisted incident and scenario summary.
- **Features** — capability directory linking to the platform's operational workspaces.
- **Monitoring** — persisted telemetry samples and live detector/RCA worker status.
- **Topology** — service dependency view.
- **ML Detection** — backend Isolation Forest training and scored observation investigation.
- **Incidents** — incident lifecycle, evidence, hypotheses, impact and collaboration.
- **Simulation** — controlled scenario catalog and bounded test-environment runs.
- **Fault Lab** — real, bounded faults against allowlisted local Nimbus containers, with observed telemetry and incident-response visibility.
- **Evaluation** — measured scenario outcomes and accuracy summaries.
- **Handoff** — operational handoff view.

The former 34-stage catalogue is not exposed in the main UI. Backend modules, APIs, tests and documentation remain in the repository.

## Isolation Forest workspace

The ML workspace calls the authenticated backend endpoints:

- `GET /api/ml/isolation-forest/status` — dependency, observed-sample readiness and persisted model metadata.
- `POST /api/ml/isolation-forest/train` — explicitly fits and persists the Isolation Forest estimator.
- `POST /api/ml/isolation-forest/detect` — loads the persisted estimator and scores the latest observed telemetry without retraining.
- `POST /api/ml/isolation-forest/analyze` — backward-compatible combined train-and-detect operation.

Only persisted telemetry whose source is not `simulation` is considered. The model uses the value, first difference, rolling mean and rolling standard deviation for each service/metric series. The fitted model and metadata are persisted under `II_MODEL_DIR`; the Compose deployment mounts a dedicated named volume at `/var/lib/ii/models`. At least 12 valid observations are required in an individual service/metric series. Isolation Forest scores are anomaly rankings, not root-cause explanations. Use the Incident Room RCA workflow for evidence-based causal investigation.

The monitoring and ML workspaces require an authenticated bearer token. Set it in **Settings → API access**. The ML analysis action trains on the currently available observed dataset; it does not manufacture synthetic predictions.


## ML engineering validation and limitations

The Isolation Forest pipeline now trains separate models per service/metric series so values with different units are not pooled into one estimator. Features are `value`, first difference, causal rolling mean and causal rolling standard deviation. The rolling window uses only the current and previous observations. The model does not apply standard scaling: Isolation Forest is tree-based and does not rely on Euclidean distance; per-series grouping also avoids cross-unit scale domination.

Data quality reporting counts invalid numeric types, non-finite values, invalid timestamps, duplicate service/metric/timestamp observations and telemetry gaps. The database schema declares telemetry value and timestamp NOT NULL, so SQL NULLs are normally rejected at ingestion; the ML quality report still records feature-level missingness. Invalid records are rejected, not zero-filled. Engineered missing values are median-imputed only if encountered, using medians learned from the training split. IQR outliers are counted and retained for anomaly scoring rather than silently removed.

Evaluation uses a chronological 80/20 split independently per service/metric series. Preprocessing medians and the evaluation estimator are fit only on the earlier training partition. Holdout diagnostics include flagged rate, score distribution, random-seed label agreement and contamination sensitivity where sample counts permit. There are no supervised metrics (precision, recall, F1, ROC-AUC or PR-AUC) because the telemetry table has no ground-truth anomaly labels. A warning validation status is intentional: unsupervised diagnostics are not proof of operational accuracy.

Model configuration is persisted with a version ID and immutable versioned artifact. The active model is saved separately for backward-compatible loading. Inference reuses the persisted estimator and preprocessing medians; unmodelled or under-sized service/metric series are skipped and counted. Drift output compares current feature medians with the training reference in IQR units; this is a feature-distribution warning only, not evidence of performance degradation.

### ML audit classification (this build)

| Area | Status | Evidence / limitation |
|---|---|---|
| Missing values | Implemented and tested | Feature-level percentages; training-only median imputation path; invalid source values rejected. DB schema prevents SQL NULL values in core telemetry columns. |
| Duplicate handling | Implemented and tested | Duplicate service/metric/normalized timestamp records counted and deduplicated. |
| Outlier treatment | Implemented and tested | IQR outlier counts reported; outliers retained for model scoring. |
| Data leakage prevention | Implemented and tested | Causal rolling features; chronological holdout; imputation fit on training partition only. |
| Temporal validation | Implemented and tested | Per-series chronological 80/20 split; very short series marked not evaluated. |
| Generalization checks | Implemented but not fully tested | Holdout diagnostics and seed agreement; no labelled ground truth or broad production window study. |
| Feature engineering | Implemented and tested | Value, delta, rolling mean/std per service/metric; no additional metrics are invented. |
| Hyperparameter selection | Implemented but not fully tested | Documented defaults plus contamination sensitivity diagnostics; no labelled tuning target. |
| Model evaluation | Implemented but not fully tested | Unsupervised holdout diagnostics; supervised metrics not applicable without labels. |
| Model stability | Implemented but not fully tested | Pairwise anomaly-label agreement across three seeds on holdout. |
| Model persistence | Implemented and tested | Joblib artifact, immutable versioned artifact and metadata. |
| Drift monitoring | Implemented but not fully tested | Median shift in training IQR units; heuristic only. |
| Reproducibility | Implemented and tested | Fixed random_state and persisted hyperparameters. |
| Training/inference consistency | Implemented and tested | Persisted per-series feature order and training medians reused at inference. |

Run the focused regression tests with:
`PYTHONPATH=shared/python:services/incident-platform:services/intelligence-engine pytest -q tests/integration/test_isolation_forest_quality.py tests/integration/test_live_detection.py`


## ML experimental ground-truth evaluation

The ML Detection tab includes a separate service-level evaluation workflow.
Faulty labels come only from recovery-verified Fault Lab runs; normal labels
come only from separately approved, evidence-backed healthy control windows
collected after model training. Training-baseline windows are excluded from
evaluation. See `docs/ML_GROUND_TRUTH_EXPERIMENTAL_EVALUATION.md` for the
evaluation unit, leakage controls, metrics, confidence-interval policy and
reproducible workflow. Apply the new migration with
`python3 scripts/setup/migrate.py` (do not use `--reset`).


## ML train/validation/test protocol

See [`docs/ML_TRAIN_VALIDATION_TEST_PROTOCOL.md`](docs/ML_TRAIN_VALIDATION_TEST_PROTOCOL.md) for the strict chronological split, final held-out evaluation, sample gates, and recommended real-experiment collection targets.
