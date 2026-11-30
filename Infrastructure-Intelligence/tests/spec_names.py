"""The 50 scenarios exactly as listed in the project specification (task text, 'THE 50 REQUIRED FAILURE SCENARIOS'). The test suite compares the
definitions against this list so a scenario can never be silently renamed, dropped or re-categorised."""
SPEC = {
    "database": [
        ("F01", "Connection-pool exhaustion"), ("F02", "Lock contention / deadlock"), ("F03", "Slow-query regression"), ("F04", "Read-replica lag"),
        ("F05", "Storage saturation"), ("F06", "Connection refusal"), ("F07", "WAL/log pressure"), ("F08", "Clock skew"),
        ("F09", "Failover + stale topology"), ("F10", "Hot partition / key skew")],
    "api": [
        ("F11", "Endpoint latency"), ("F12", "5xx burst"), ("F13", "Timeout mismatch"), ("F14", "Thread/goroutine starvation"), ("F15", "Memory leak"),
        ("F16", "Circuit breaker opens"), ("F17", "Retry amplification"), ("F18", "Payload explosion"), ("F19", "Schema incompatibility"), ("F20", "Slow dependency fan-out")],
    "redis_queue": [
        ("F21", "Redis unavailable"), ("F22", "Cache stampede"), ("F23", "Stale cache"), ("F24", "Hot-key concentration"), ("F25", "Eviction storm"),
        ("F26", "Worker backlog"), ("F27", "Poison message"), ("F28", "Duplicate delivery"), ("F29", "Out-of-order events"), ("F30", "Queue partition imbalance")],
    "business": [
        ("F31", "Payment timeout"), ("F32", "Payment partial outage"), ("F33", "Delayed payment callback"), ("F34", "Duplicate payment request"),
        ("F35", "Payment latency degradation"), ("F36", "Inventory unavailable"), ("F37", "Inventory stale-read race"), ("F38", "Order-service partial failure"),
        ("F39", "Search/index lag"), ("F40", "Notification storm")],
    "network_resource_distributed": [
        ("F41", "API↔DB latency"), ("F42", "Packet loss"), ("F43", "Connection resets"), ("F44", "DNS failure"), ("F45", "One-way network partition"),
        ("F46", "CPU saturation"), ("F47", "Memory/OOM risk"), ("F48", "Bad configuration rollout"), ("F49", "Realtime stale state / split-brain"), ("F50", "Partial recovery / regression")],
}
SPEC_FLAT = {sid: (name, cat) for cat, items in SPEC.items() for sid, name in items}
