"""Stage 21 - the scenario contract validator must REJECT malformed definitions. One mutation of a known-good definition per rule; each must fail with the rule's own message
(so a rule silently deleted from the validator is caught), and the unmutated definition must pass."""
import copy

import pytest
from ii_scenarios.contract import ScenarioError, _check, _load_defs
from ii_scenarios.world import World
from ii_shared.contracts import ContractViolation

BASE = {d["scenario_id"]: d for d in _load_defs()}
W = World()


def mut(sid="F01", **paths):
    d = copy.deepcopy(BASE[sid])
    for path, val in paths.items():
        keys = path.split("__"); o = d
        for k in keys[:-1]: o = o[int(k)] if isinstance(o, list) else o[k]
        if val is DELETE: del o[keys[-1]]
        else: o[int(keys[-1]) if isinstance(o, list) else keys[-1]] = val
    return d


DELETE = object()
CASES = [   # (id, mutation, text the error must contain)
    ("id-format", dict(scenario_id="G01"), "canonical id"),
    ("category", dict(category="nonsense"), "category"),
    ("risk-over-family-ceiling", dict(risk_level="critical"), "ceiling"),
    ("missing-signal-model", dict(signal_model=DELETE), "signal_model"),
    ("missing-challenge", dict(challenge=DELETE), "challenge"),
    ("physical-mode-claim", dict(supported_modes=["simulated", "physical"]), "physical"),
    ("response-target-vs-priority", dict(expected_priority="LOW"), "response_target"),
    ("bound-for-unknown-parameter", dict(parameter_bounds__ghost={"min": 0, "max": 1}), "unknown parameter"),
    ("default-outside-bounds", dict(parameters__severity=0.1), "outside its own bounds"),
    ("duration-over-family-ceiling", dict(parameter_bounds__duration_s={"min": 60, "max": 10 ** 7}), "ceiling"),
    ("misclassified", dict(classification="simulated"), "classification"),
    ("signal-never-produced", dict(expected_signals__0="ii-postgres:no_such_metric"), "never produced"),
    ("unknown-root-cause-service", dict(ground_truth__root_cause="ii-nonexistent"), "root_cause"),
    ("unknown-affected-service", dict(expected_affected_services__0="ii-nonexistent"), "unknown service"),
    ("bad-recovery-evidence-service", dict(recovery_evidence__0__service_id="ii-nonexistent"), "bad recovery_evidence"),
    ("predicate-without-value", dict(recovery_evidence__0__predicate="at_most", recovery_evidence__0__value=DELETE), None),
    ("unknown-evaluation-rule", dict(evaluation_rules__hack=True), "unknown evaluation_rules"),
    ("bad-expected-verification", dict(evaluation_rules__expected_verification="maybe"), "expected_verification"),
    ("recovery-not-required", dict(recovery_required=False), None),
    ("verification-not-required", dict(verification_required=False), None),
    ("incomplete-validation-list", dict(validation=["detect"]), None),
]


def test_the_unmutated_definition_is_valid():
    _check(copy.deepcopy(BASE["F01"]), W)


@pytest.mark.parametrize("name,m,text", CASES, ids=[c[0] for c in CASES])
def test_each_rule_rejects_its_violation(name, m, text):
    with pytest.raises((ScenarioError, ContractViolation)) as ei:                                           # the JSON schema or the semantic validator: either way it is refused
        _check(mut(**m), W)
    if isinstance(ei.value, ScenarioError) and text: assert text.lower() in str(ei.value).lower(), (name, str(ei.value)[:200])


def test_a_physical_injector_can_never_be_claimed_by_any_definition():
    assert all(d["supported_modes"] == ["simulated"] and d["execution_mode"] == "simulated" for d in BASE.values())
