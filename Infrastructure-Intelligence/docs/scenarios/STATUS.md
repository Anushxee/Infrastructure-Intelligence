# Scenario status (measured)

Produced by `scripts/test/scenario_sweep.py`: every scenario was started, observed, recovered and judged **through the real HTTP API** on a throw-away database.
**Every run is a controlled SIMULATION** (the scenario's signal model produces telemetry that goes through the real detector, correlator, RCA and impact engines). No fault was physically injected into Nimbus Store in this environment; `classification: nimbus-real` only means the faulted services are real Nimbus services.
Times are *simulated* time. Verdicts are judged against each scenario's own `evaluation_rules`; priority is measured but not part of PASS/FAIL (Stage 20 tunes it).

**50 scenarios** | PASS 38 | PARTIAL 12 | FAIL 0 | RCA correct 37, wrong 5, abstained 8 | recovery verified 47 | priority matched 23/50 | mean detection latency 27s | sweep took 107s

| ID | Scenario | Class | Verdict | RCA | Verification | Priority = expected | Detect (s) | Compression |
|---|---|---|---|---|---|---|---|---|
| F01 | Connection-pool exhaustion | nimbus-real | PASS | CORRECT (PLAUSIBLE) | VERIFIED | yes | 30 | x19.0 |
| F02 | Lock contention / deadlock | nimbus-real | PASS | CORRECT (CONFIDENT) | VERIFIED | yes | 30 | x8.0 |
| F03 | Slow-query regression | nimbus-real | PARTIAL | WRONG (CONFIDENT) | VERIFIED | no | 30 | x4.0 |
| F04 | Read-replica lag | nimbus-real | PASS | CORRECT (PLAUSIBLE) | VERIFIED | no | 30 | x2.0 |
| F05 | Storage saturation | nimbus-real | PASS | CORRECT (CONFIDENT) | VERIFIED | yes | 60 | x5.0 |
| F06 | Connection refusal | nimbus-real | PASS | CORRECT (CONFIDENT) | VERIFIED | yes | 15 | x10.0 |
| F07 | WAL/log pressure | nimbus-real | PASS | CORRECT (CONFIDENT) | VERIFIED | no | 30 | x4.0 |
| F08 | Clock skew | nimbus-real | PASS | CORRECT (CONFIDENT) | VERIFIED | no | 30 | x6.0 |
| F09 | Failover + stale topology | nimbus-real | PASS | CORRECT (PLAUSIBLE) | VERIFIED | yes | 15 | x13.0 |
| F10 | Hot partition / key skew | nimbus-real | PASS | CORRECT (CONFIDENT) | VERIFIED | no | 30 | x4.0 |
| F11 | Endpoint latency | nimbus-real | PASS | CORRECT (PLAUSIBLE) | VERIFIED | yes | 30 | x4.0 |
| F12 | 5xx burst | nimbus-real | PASS | CORRECT (PLAUSIBLE) | VERIFIED | yes | 15 | x17.0 |
| F13 | Timeout mismatch | nimbus-real | PASS | CORRECT (PLAUSIBLE) | VERIFIED | yes | 15 | x4.0 |
| F14 | Thread/goroutine starvation | nimbus-real | PASS | CORRECT (PLAUSIBLE) | VERIFIED | yes | 30 | x6.0 |
| F15 | Memory leak | nimbus-real | PARTIAL | WRONG (PLAUSIBLE) | REGRESSED | no | 45 | x3.0 |
| F16 | Circuit breaker opens | simulated | PASS | CORRECT (PLAUSIBLE) | VERIFIED | no | 30 | x4.0 |
| F17 | Retry amplification | nimbus-real | PARTIAL | WRONG (PLAUSIBLE) | VERIFIED | yes | 30 | x6.0 |
| F18 | Payload explosion | nimbus-real | PASS | CORRECT (PLAUSIBLE) | VERIFIED | no | 30 | x4.0 |
| F19 | Schema incompatibility | nimbus-real | PARTIAL | WRONG (PLAUSIBLE) | VERIFIED | yes | 30 | x3.0 |
| F20 | Slow dependency fan-out | simulated | PASS | CORRECT (PLAUSIBLE) | VERIFIED | no | 30 | x4.0 |
| F21 | Redis unavailable | simulated | PASS | CORRECT (PLAUSIBLE) | VERIFIED | yes | 15 | x8.0 |
| F22 | Cache stampede | simulated | PASS | CORRECT (PLAUSIBLE) | VERIFIED | no | 15 | x5.0 |
| F23 | Stale cache | simulated | PASS | CORRECT (PLAUSIBLE) | VERIFIED | no | 30 | x1.0 |
| F24 | Hot-key concentration | simulated | PASS | CORRECT (PLAUSIBLE) | VERIFIED | no | 30 | x6.0 |
| F25 | Eviction storm | simulated | PARTIAL | ABSTAINED (UNCERTAIN) | VERIFIED | no | 30 | x8.0 |
| F26 | Worker backlog | simulated | PARTIAL | WRONG (PLAUSIBLE) | NOT_RECOVERED | no | 30 | x4.0 |
| F27 | Poison message | simulated | PARTIAL | ABSTAINED (UNCERTAIN) | VERIFIED | no | 15 | x4.0 |
| F28 | Duplicate delivery | simulated | PASS | CORRECT (PLAUSIBLE) | VERIFIED | yes | 30 | x4.0 |
| F29 | Out-of-order events | simulated | PASS | CORRECT (PLAUSIBLE) | VERIFIED | no | 30 | x4.0 |
| F30 | Queue partition imbalance | simulated | PASS | CORRECT (PLAUSIBLE) | VERIFIED | no | 30 | x3.0 |
| F31 | Payment timeout | simulated | PASS | CORRECT (PLAUSIBLE) | VERIFIED | yes | 30 | x8.0 |
| F32 | Payment partial outage | simulated | PASS | CORRECT (PLAUSIBLE) | VERIFIED | yes | 15 | x3.0 |
| F33 | Delayed payment callback | simulated | PASS | CORRECT (PLAUSIBLE) | VERIFIED | no | 30 | x2.0 |
| F34 | Duplicate payment request | nimbus-real | PASS | CORRECT (PLAUSIBLE) | VERIFIED | yes | 15 | x4.0 |
| F35 | Payment latency degradation | simulated | PASS | CORRECT (PLAUSIBLE) | VERIFIED | no | 30 | x5.0 |
| F36 | Inventory unavailable | simulated | PASS | CORRECT (PLAUSIBLE) | VERIFIED | yes | 15 | x6.0 |
| F37 | Inventory stale-read race | simulated | PASS | CORRECT (PLAUSIBLE) | VERIFIED | no | 30 | x3.0 |
| F38 | Order-service partial failure | nimbus-real | PASS | CORRECT (PLAUSIBLE) | VERIFIED | yes | 15 | x4.0 |
| F39 | Search/index lag | simulated | PARTIAL | ABSTAINED (UNCERTAIN) | VERIFIED | no | 30 | x2.0 |
| F40 | Notification storm | simulated | PASS | ABSTAINED (UNCERTAIN) | VERIFIED | no | 30 | x3.0 |
| F41 | API↔DB latency | nimbus-real | PASS | CORRECT (PLAUSIBLE) | VERIFIED | yes | 30 | x5.0 |
| F42 | Packet loss | nimbus-real | PARTIAL | ABSTAINED (UNCERTAIN) | VERIFIED | no | 30 | x3.0 |
| F43 | Connection resets | nimbus-real | PARTIAL | ABSTAINED (UNCERTAIN) | VERIFIED | no | 15 | x3.0 |
| F44 | DNS failure | nimbus-real | PASS | CORRECT (PLAUSIBLE) | VERIFIED | yes | 30 | x6.0 |
| F45 | One-way network partition | nimbus-real | PASS | CORRECT (PLAUSIBLE) | VERIFIED | yes | 15 | x4.0 |
| F46 | CPU saturation | nimbus-real | PASS | CORRECT (PLAUSIBLE) | VERIFIED | no | 30 | x5.0 |
| F47 | Memory/OOM risk | nimbus-real | PARTIAL | ABSTAINED (UNCERTAIN) | VERIFIED | no | 60 | x3.0 |
| F48 | Bad configuration rollout | nimbus-real | PASS | CORRECT (PLAUSIBLE) | VERIFIED | yes | 15 | x5.0 |
| F49 | Realtime stale state / split-brain | simulated | PARTIAL | ABSTAINED (UNCERTAIN) | VERIFIED | no | 30 | x2.0 |
| F50 | Partial recovery / regression | simulated | PASS | CORRECT (PLAUSIBLE) | NOT_RECOVERED | yes | 30 | x5.0 |
