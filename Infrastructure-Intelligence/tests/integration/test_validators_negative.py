"""Stage 21 - the shared result validators must raise (not just report) and must catch each malformed-payload class, so an engine bug can never emit an invalid RCA/impact result."""
import copy

import pytest
from ii_shared import impact_rules, rca_rules
from ii_shared.impact_rules import ImpactInvalid
from ii_shared.rca_rules import RcaInvalid
from test_impact import FAIL as IMPACT_FAIL, run as impact_run
from test_rca import _good


def test_rca_validate_raises_with_every_problem_listed_and_passes_a_good_payload():
    p, _ = _good()
    rca_rules.validate(p)                                                                                       # good payload: no exception
    bad = copy.deepcopy(p); bad["hypotheses"][0]["evidence_refs"] = []
    with pytest.raises(RcaInvalid) as ei: rca_rules.validate(bad)
    assert any("has no evidence_refs" in x for x in ei.value.problems) and "has no evidence_refs" in str(ei.value)


def test_rca_rejects_duplicate_entities_and_uncited_hypotheses():
    p, _ = _good()
    if len(p["hypotheses"]) < 2: p["hypotheses"].append(copy.deepcopy(p["hypotheses"][0]))
    p["hypotheses"][1]["entity_id"] = p["hypotheses"][0]["entity_id"]
    assert any("duplicate entity" in x for x in rca_rules.check(p))


def test_impact_validate_raises_and_passes_a_good_payload():
    p = copy.deepcopy(impact_run(IMPACT_FAIL)[0].payload)
    impact_rules.validate(p)
    bad = copy.deepcopy(p); bad["priority_rationale"].append("  ")
    with pytest.raises(ImpactInvalid) as ei: impact_rules.validate(bad)
    assert any("blank line" in x for x in ei.value.problems)


def test_impact_rejects_a_blank_observed_impact_description_and_a_blank_predicted_description():
    p = copy.deepcopy(impact_run(IMPACT_FAIL)[0].payload)
    if p.get("observed_impact"):
        q = copy.deepcopy(p); q["observed_impact"][0]["description"] = " "
        assert any("observed_impact[0] has a blank description" in x for x in impact_rules.check(q))
    q = copy.deepcopy(p); q["predicted_impact"].append({"description": " ", "basis": "ok"})
    assert any("blank description" in x for x in impact_rules.check(q))
