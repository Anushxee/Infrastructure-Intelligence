"""Incident state machine. Pure and data-driven (shared/constants/incident_state_machine.json).

ALL status changes must pass through Machine.check(); nothing else in the platform is allowed to write incidents.status.
Guards model the spec's two evidence-gated edges:
    RECOVERY_VERIFY -> RESOLVED  requires 'recovery_verified'   (no human may just click Resolved)
    RESOLVED -> REOPENED         requires 'verified_regression' (only a verified regression reopens)
D-27: backward edges (config key 'backward') are allowed but ALWAYS need a non-empty reason; so does RESOLVED -> REOPENED.
"""
from __future__ import annotations
import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from ii_shared import contracts


class InvalidTransition(Exception):
    def __init__(self, code: str, message: str, from_status: str, to_status: str):
        self.code, self.message, self.from_status, self.to_status = code, message, from_status, to_status
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class Machine:
    initial: str
    transitions: dict[str, tuple[str, ...]]
    guards: dict[str, str]                       # "A->B" -> guard name
    order: tuple[str, ...] = ()                  # the forward lifecycle; used to prove every other edge is explicitly declared backward
    backward: frozenset[str] = frozenset()       # D-27: "A->B" edges that move backwards (controlled)
    reason_required: frozenset[str] = frozenset()  # "A->B" edges that need a non-empty reason (all backward edges + reopen)

    @property
    def statuses(self) -> tuple[str, ...]:
        return tuple(self.transitions)

    @property
    def terminal(self) -> tuple[str, ...]:
        return tuple(s for s, t in self.transitions.items() if not t)

    @property
    def active(self) -> tuple[str, ...]:
        """Statuses from which FALSE_POSITIVE is reachable = incidents still being handled."""
        return tuple(s for s, t in self.transitions.items() if "FALSE_POSITIVE" in t)

    def allowed(self, from_status: str) -> tuple[str, ...]:
        return self.transitions[from_status]

    def required_guard(self, from_status: str, to_status: str) -> str | None:
        return self.guards.get(f"{from_status}->{to_status}")

    def is_backward(self, from_status: str, to_status: str) -> bool:
        return f"{from_status}->{to_status}" in self.backward

    def needs_reason(self, from_status: str, to_status: str) -> bool:
        return f"{from_status}->{to_status}" in self.reason_required

    def check(self, from_status: str, to_status: str, satisfied_guards: frozenset[str] | set[str] = frozenset(), reason: str | None = None) -> None:
        for s in (from_status, to_status):
            if s not in self.transitions:
                raise InvalidTransition("UNKNOWN_STATUS", f"unknown status {s!r}", from_status, to_status)
        if to_status not in self.transitions[from_status]:
            allowed = ", ".join(self.transitions[from_status]) or "none (terminal)"
            raise InvalidTransition("INVALID_TRANSITION", f"{from_status} -> {to_status} is not allowed (allowed: {allowed})", from_status, to_status)
        g = self.required_guard(from_status, to_status)
        if g and g not in satisfied_guards:
            raise InvalidTransition("GUARD_FAILED", f"{from_status} -> {to_status} requires evidence '{g}' which is not satisfied", from_status, to_status)
        if self.needs_reason(from_status, to_status) and not (reason and reason.strip()):
            raise InvalidTransition("REASON_REQUIRED", f"{from_status} -> {to_status} requires a non-empty reason", from_status, to_status)


def _validate(m: Machine) -> None:
    """Config must agree with the frozen incident_status contract and be internally consistent."""
    enum = set(contracts._registry(str(contracts.shared_dir()))[1]["incidents/incident_status.schema.json"]["enum"])
    if set(m.transitions) != enum:
        raise ValueError(f"state machine statuses {sorted(m.transitions)} != contract enum {sorted(enum)}")
    for s, targets in m.transitions.items():
        for t in targets:
            if t not in enum:
                raise ValueError(f"{s} -> unknown target {t}")
    for k in m.guards:
        a, b = k.split("->")
        if b not in m.transitions.get(a, ()):
            raise ValueError(f"guard {k} refers to a transition that does not exist")
    seen, stack = {m.initial}, [m.initial]
    while stack:
        for t in m.transitions[stack.pop()]:
            if t not in seen:
                seen.add(t); stack.append(t)
    if seen != enum:
        raise ValueError(f"unreachable statuses from {m.initial}: {sorted(enum - seen)}")
    idx = {x: i for i, x in enumerate(m.order)}
    for k in m.backward | m.reason_required:
        a, b = k.split("->")
        if b not in m.transitions.get(a, ()):
            raise ValueError(f"{k} is declared backward/reason-required but is not a transition")
    for k in m.backward:
        a, b = k.split("->")
        if a not in idx or b not in idx or idx[b] >= idx[a]:
            raise ValueError(f"{k} is declared backward but does not go backwards in 'order'")
    for a, targets in m.transitions.items():
        for b in targets:
            if a in idx and b in idx and f"{a}->{b}" not in m.backward and idx[b] != idx[a] + 1:
                raise ValueError(f"{a}->{b} moves {'backward' if idx[b] < idx[a] else 'forward by more than one'} and is not declared in 'backward'")
    if not m.reason_required >= m.backward:
        raise ValueError("every backward transition must require a reason")


@lru_cache(maxsize=None)
def load_machine(path: str | None = None) -> Machine:
    p = Path(path) if path else contracts.shared_dir() / "constants" / "incident_state_machine.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    m = Machine(d["initial"], {k: tuple(v) for k, v in d["transitions"].items()}, dict(d.get("guards", {})), tuple(d.get("order", ())),
                frozenset(d.get("backward", ())), frozenset(d.get("reason_required", ())))
    _validate(m)
    return m
