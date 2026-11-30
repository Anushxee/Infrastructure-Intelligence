"""G1 - shared contracts: every schema is valid; every golden VALID example passes; every INVALID example fails."""
import json
from pathlib import Path
import pytest
from jsonschema import Draft202012Validator
from ii_intel import contracts
from ii_intel.contracts import ContractViolation

SHARED = contracts.shared_dir()
EX = SHARED / "contracts" / "examples"
ENTITY_SCHEMA = {
    "metric": "telemetry/metric.schema.json", "claim": "evidence/claim.schema.json", "change_event": "evidence/change_event.schema.json", "evidence": "evidence/evidence.schema.json",
    "incident": "incidents/incident.schema.json", "scenario": "scenarios/scenario.schema.json",
    "scenario_run": "scenarios/scenario_run.schema.json", "topology_snapshot": "topology/topology_snapshot.schema.json",
}


def _check(stem, instance):
    (contracts.validate_event if stem.startswith("event_") else
     (lambda i: contracts.validate(ENTITY_SCHEMA[stem], i)))(instance)


def _examples(kind):
    return sorted(p for p in EX.glob(f"*.{kind}.json"))


def test_every_schema_is_valid_draft_2020_12():
    names = contracts.schema_names()
    assert len(names) >= 17
    for n in names:
        reg, ids = contracts._registry(str(SHARED))
        Draft202012Validator.check_schema(ids[n])


@pytest.mark.parametrize("path", _examples("valid"), ids=lambda p: p.name)
def test_golden_valid_examples_pass(path):
    _check(path.name.split(".")[0], json.loads(path.read_text()))


@pytest.mark.parametrize("path", _examples("invalid"), ids=lambda p: p.name)
def test_golden_invalid_examples_fail(path):
    with pytest.raises(ContractViolation):
        _check(path.name.split(".")[0], json.loads(path.read_text()))


def test_every_frozen_event_type_has_valid_and_invalid_example():
    for et in contracts.EVENT_PAYLOAD_SCHEMAS:
        stem = "event_" + et.lower()
        assert (EX / f"{stem}.valid.json").exists() and (EX / f"{stem}.invalid.json").exists(), et


def test_envelope_rejects_renamed_or_extra_fields():
    ev = json.loads((EX / "event_envelope.valid.json").read_text())
    renamed = {("id" if k == "event_id" else k): v for k, v in ev.items()}
    with pytest.raises(ContractViolation):
        contracts.validate_event(renamed)
    with pytest.raises(ContractViolation):
        contracts.validate_event({**ev, "surprise": 1})


def test_payload_renamed_field_is_caught():
    ev = json.loads((EX / "event_anomaly_detected.valid.json").read_text())
    ev["payload"]["observed"] = ev["payload"].pop("observed_value")
    with pytest.raises(ContractViolation):
        contracts.validate_event(ev)


def test_rca_may_decline_to_name_a_suspect_but_never_without_evidence_when_it_does():
    ev = json.loads((EX / "event_rca_result.valid.json").read_text())
    ev["payload"].update(primary_suspect=None, confidence_state="UNCERTAIN", evidence=[], hypotheses=[])
    contracts.validate_event(ev)                       # uncertainty is allowed
    ev["payload"].update(primary_suspect="ii-postgres")
    with pytest.raises(ContractViolation):             # a claim with no evidence is not
        contracts.validate_event(ev)


def test_impact_requires_a_rationale():
    ev = json.loads((EX / "event_impact_result.valid.json").read_text())
    ev["payload"]["priority_rationale"] = []
    with pytest.raises(ContractViolation):
        contracts.validate_event(ev)


def test_response_targets_are_only_10_30_120():
    ev = json.loads((EX / "event_impact_result.valid.json").read_text())
    ev["payload"]["response_target_minutes"] = 15
    with pytest.raises(ContractViolation):
        contracts.validate_event(ev)


def test_service_id_must_not_be_a_runtime_container_id():
    ev = json.loads((EX / "event_anomaly_detected.valid.json").read_text())
    ev["payload"]["service_id"] = "container:ab12cd34"
    with pytest.raises(ContractViolation):
        contracts.validate_event(ev)
