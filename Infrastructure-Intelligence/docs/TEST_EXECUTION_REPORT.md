# Test execution report — final closure pass

## Fresh selected test groups

| Command | Result |
|---|---|
| `PYTHONPATH=services/incident-platform:services/intelligence-engine:shared/python pytest -q tests/integration/test_isolation_forest_quality.py tests/integration/test_live_detection.py tests/integration/test_otel_bridge.py` | **44 passed** |
| `PYTHONPATH=services/incident-platform:services/intelligence-engine:shared/python pytest -q tests/contract` | **60 passed** |
| `PYTHONPATH=services/incident-platform:services/intelligence-engine:shared/python pytest -q tests/scenarios` | **210 passed** |
| `PYTHONPATH=services/incident-platform:services/intelligence-engine:shared/python pytest -q tests/integration/test_compose_deployment.py tests/integration/test_correlation.py tests/integration/test_evaluation_audit.py tests/integration/test_fault_campaign.py tests/integration/test_impact.py tests/integration/test_mvp_repairs.py tests/integration/test_nimbus_store_contract.py tests/integration/test_port_isolation.py tests/integration/test_topology_graph.py tests/integration/test_topology_normalizer.py tests/integration/test_validators_negative.py` | **182 passed** |
| `PYTHONPATH=services/incident-platform:services/intelligence-engine:shared/python pytest -q tests/integration/test_live_rca.py tests/integration/test_final_closure_features.py` | **18 passed** |
| `PYTHONPATH=services/incident-platform:services/intelligence-engine:shared/python python -m compileall -q services/incident-platform services/intelligence-engine shared/python scripts tests` | **PASSED** |
| `find frontend/incident-room -name '*.js' -print0 \| xargs -0 -n1 node --check` | **PASSED** |

The five non-overlapping groups above total **514 passed tests**. This is not a full-suite pass.

## Full collection

`pytest --collect-only -q` discovered **745 tests** and reported **31 collection errors**. All 31 errors originate from `ModuleNotFoundError: No module named 'psycopg'` while importing the API application. Runtime requirements already declare `psycopg[binary]` and `psycopg_pool`; the package index is unavailable from this offline environment. No tests were excluded to conceal this blocker.

## Not run / blocked

- PostgreSQL migrations 0011/0012 and live SQL execution: **BLOCKED / NOT RUN**.
- Real database advisory-lock and concurrent-worker tests: **BLOCKED / NOT RUN**.
- Docker Compose deployment and physical fault injection: **BLOCKED** (`docker` executable unavailable).
- Browser end-to-end validation: **NOT RUN**.
- Full 34-stage behavioral run: **INCOMPLETE**.

The selected passing groups and static checks must not be represented as a full-suite or deployment pass.
