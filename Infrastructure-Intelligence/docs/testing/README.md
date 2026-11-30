# Test strategy (Stage 21)

All commands need PostgreSQL (`bash scripts/setup/ensure_postgres.sh`); browser tests need Playwright's Chromium; realtime tests need `redis-server`.
`II_REQUIRE_DB=1 II_REQUIRE_BROWSER=1 python3 -m pytest tests -q` is the whole suite (about 9 minutes). A missing dependency is a **failure** with those variables set, never a silent skip.

| Layer | Where | What it proves |
|---|---|---|
| Unit / contract | `tests/contract`, pure-function tests inside `tests/integration` | schemas, golden events, similarity maths, validators, probes |
| Integration | `tests/integration` | engines + real PostgreSQL + real HTTP API; DB-level guards (triggers) attacked with raw SQL |
| End-to-end | `tests/end_to_end`, browser tests in `test_ui.py`, `test_realtime.py`, `test_reconnect.py` | recorded MVP baseline; real Chromium against real uvicorn + redis-server |
| Scenario | `tests/scenarios`, `test_scenario_*.py` | all 50 definitions valid; the Gate H sweep; golden verdicts (no scenario that passed may stop passing); validator rejects malformed definitions |
| Recovery | `test_recovery_gate_f.py` | RESOLVED needs measured recovery evidence; partial recovery and regression |
| Realtime / reconnect | `test_realtime.py`, `test_reconnect.py` | persist-then-broadcast, Redis outage, catch-up from every cursor, duplicate/gap handling |
| Replay | `test_replay.py` | replay is a pure fold over stored events |
| Security | `tests/security` | hostile-input fuzz of every endpoint, identity only from the token, WebSocket auth, static path traversal, secret scan, no arbitrary execution |
| Evaluation | `test_evaluation.py` | probes, aggregates computed only from stored rows, repeatable runner |
| Hardening | `test_hardening.py` | randomised state-machine walks with invariants, API restart mid-incident, two responders at once |

`tests/test_traceability.py` pins each of the 17 edge cases the spec requires (missing telemetry, stale topology, duplicate / out-of-order events, simultaneous failures, two responders, stale versions,
Redis unavailable, API restart, reconnect, partial recovery, regression after resolution, invalid scenario parameters, expired / unauthorised actions, invalid transitions, unsupported AI claims)
to named tests, and each layer to a minimum number of tests. It stops coverage rotting; it does not prove quality - mutation checks do.

## Measured coverage
Statement coverage of `services/` + `shared/python` over the whole suite (threads included, so the in-process uvicorn and scenario workers count): **97%** (5555 statements, 149 missed).
Weakest modules: `ii_scenarios/model.py` 87%, `ii_scenarios/contract.py` 90%, `scenarios/service.py` 91%. Reproduce:
```
make coverage      # writes build/coverage.txt; takes about 20 minutes (coverage slows the browser tests)
```
Coverage says which lines ran, not that they were checked. Branch coverage was not measured.

## How the tests were checked (mutation by hand)
Deleting or breaking the code a test targets must make the test fail. Done for: the stream-gap probe, the aggregate counters, the "eval" path guard, the endpoint fuzz (a deliberate 500 on a hostile query value),
the state-machine evidence guard and the reason-required rule. The first attempt at the evidence-guard mutant **survived** (walks never reached RECOVERY_VERIFY); the walks were made deeper and a test now
asserts they reach it. A mutant of an unreachable branch (a typed UUID path parameter) is rejected by validation before the code runs, so it proves nothing - noted, not counted.

## Known limits
Fuzzing is deterministic and bounded (fixed value list, 20 seeded walks), not coverage-guided. No load or performance test exists. Timing-sensitive browser tests were run under a 2x slowdown (coverage) once and passed except one real flake, fixed.
