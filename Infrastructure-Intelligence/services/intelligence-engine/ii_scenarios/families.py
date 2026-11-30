"""The ten reusable injector FAMILIES. A family owns what is genuinely shared: which services it may target, hard bounds (duration, severity),
the maximum risk it may declare and structural requirements. (No physical driver exists in this build: every run is a controlled telemetry simulation.) The scenario DATA configures the fault; there is no
per-scenario code (tests enforce: every family is used by several scenarios, no scenario id appears in this package)."""
from __future__ import annotations
from dataclasses import dataclass


@dataclass(frozen=True)
class Family:
    name: str
    title: str
    target_kinds: tuple[str, ...]          # kinds of service the PRIMARY effects may land on ('*' = any)
    max_duration_s: int                    # hard ceiling on an injected fault's duration (auto-expiry)
    risk_ceiling: str                      # highest risk_level a scenario of this family may declare
    requires: tuple[str, ...] = ()         # structural requirements on the signal_model: 'change' | 'persist_or_regress' | 'edge'
    note: str = ""


FAMILIES: dict[str, Family] = {f.name: f for f in (
    Family("database", "Database injector", ("database",), 900, "high",
           note="pool / lock / query / replication / storage / failover faults on a database service"),
    Family("api", "API injector", ("api",), 900, "medium", note="latency, errors, saturation, protection mechanisms and contract faults on an API service"),
    Family("cache", "Redis / cache injector", ("cache",), 900, "high", note="cache unavailability, stampede, staleness, hot keys, eviction"),
    Family("queue", "Queue / worker injector", ("queue", "worker"), 900, "medium", note="backlog, poison, duplicate and out-of-order delivery, partition imbalance"),
    Family("business", "Business-dependency injector", ("external", "api"), 900, "medium", note="payment / inventory / search / notification dependency faults incl. correctness"),
    Family("network", "Network injector", ("*",), 600, "medium", requires=("edge",), note="latency, loss, resets, DNS and partitions on a dependency EDGE"),
    Family("resource", "Resource injector", ("*",), 600, "medium", note="CPU / memory / OOM pressure on one service"),
    Family("config_change", "Configuration / change injector", ("*",), 900, "medium", requires=("change",), note="a deployment/config rollout (an observed change event) followed by a fault"),
    Family("distributed_state", "Distributed-state injector", ("*",), 900, "medium", note="stale state, split-brain, clock skew and ordering anomalies"),
    Family("recovery_regression", "Recovery / regression injector", ("*",), 900, "medium", requires=("persist_or_regress",),
           note="faults whose recovery is incomplete or regresses; exists to prove a partial recovery is never reported as recovered"),
)}
RISK_ORDER = ["low", "medium", "high"]
MAX_RUN_SECONDS = 3600          # hard ceiling on how long ANY run may stay ACTIVE before the sweeper expires it


def family_of(injector_type: str) -> Family:
    fam = injector_type.split(".", 1)[0]
    if fam not in FAMILIES:
        raise KeyError(f"unknown injector family {fam!r}; allowed: {sorted(FAMILIES)}")
    return FAMILIES[fam]
