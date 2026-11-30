"""Stage 4 - incident state machine: every valid and every invalid transition, guards, config integrity."""
import itertools, json
import pytest
from ii_platform.incident.priority import provisional_priority, response_deadline, response_target_minutes
from ii_platform.incident.state import InvalidTransition, Machine, load_machine
from datetime import datetime, timezone

ALL = ["DETECTED", "ACKNOWLEDGED", "TRIAGED", "INVESTIGATING", "MITIGATING", "RECOVERY_VERIFY", "RESOLVED", "FALSE_POSITIVE", "REOPENED"]
# Hand-written from the spec text (NOT read from the config) so this test can catch a wrong config:
#   DETECTED -> ACKNOWLEDGED -> TRIAGED -> INVESTIGATING -> MITIGATING -> RECOVERY_VERIFY -> RESOLVED
#   any ACTIVE state -> FALSE_POSITIVE ;  RESOLVED -> REOPENED
EXPECTED_VALID = {
    ("DETECTED", "ACKNOWLEDGED"), ("ACKNOWLEDGED", "TRIAGED"), ("TRIAGED", "INVESTIGATING"), ("INVESTIGATING", "MITIGATING"),
    ("MITIGATING", "RECOVERY_VERIFY"), ("RECOVERY_VERIFY", "RESOLVED"),
    ("DETECTED", "FALSE_POSITIVE"), ("ACKNOWLEDGED", "FALSE_POSITIVE"), ("TRIAGED", "FALSE_POSITIVE"), ("INVESTIGATING", "FALSE_POSITIVE"),
    ("MITIGATING", "FALSE_POSITIVE"), ("RECOVERY_VERIFY", "FALSE_POSITIVE"), ("REOPENED", "FALSE_POSITIVE"),
    ("RESOLVED", "REOPENED"), ("REOPENED", "INVESTIGATING"),          # last one = interpretation D-28
    ("MITIGATING", "INVESTIGATING"), ("RECOVERY_VERIFY", "MITIGATING"), ("RECOVERY_VERIFY", "INVESTIGATING"),     # D-27 (owner decision): controlled backward edges
}
BACKWARD = {("MITIGATING", "INVESTIGATING"), ("RECOVERY_VERIFY", "MITIGATING"), ("RECOVERY_VERIFY", "INVESTIGATING")}
REASON_REQUIRED = BACKWARD | {("RESOLVED", "REOPENED")}
GUARDED = {("RECOVERY_VERIFY", "RESOLVED"): "recovery_verified", ("RESOLVED", "REOPENED"): "verified_regression"}
ALL_GUARDS = frozenset(GUARDED.values())
M = load_machine()


@pytest.mark.parametrize("a,b", list(itertools.product(ALL, ALL)), ids=lambda x: x)
def test_every_one_of_the_81_status_pairs(a, b):
    """Valid pairs pass (with all guards satisfied); every other pair - including X->X - raises INVALID_TRANSITION."""
    if (a, b) in EXPECTED_VALID:
        M.check(a, b, ALL_GUARDS, "reason given")
    else:
        with pytest.raises(InvalidTransition) as e:
            M.check(a, b, ALL_GUARDS)
        assert e.value.code == "INVALID_TRANSITION"


def test_config_matches_handwritten_expectation_exactly():
    assert {(a, b) for a in ALL for b in M.allowed(a)} == EXPECTED_VALID


@pytest.mark.parametrize("pair,guard", list(GUARDED.items()))
def test_guarded_transitions_fail_without_their_evidence(pair, guard):
    with pytest.raises(InvalidTransition) as e:
        M.check(*pair)
    assert e.value.code == "GUARD_FAILED" and guard in e.value.message
    with pytest.raises(InvalidTransition):
        M.check(*pair, {"some_other_guard"})
    M.check(*pair, {guard}, "reason given")


def test_unguarded_transitions_need_no_guard():
    for a, b in EXPECTED_VALID - set(GUARDED) - REASON_REQUIRED:
        M.check(a, b)


def test_cannot_skip_stages_or_go_backwards_except_the_declared_d27_edges():
    for a, b in [("DETECTED", "INVESTIGATING"), ("DETECTED", "RESOLVED"), ("TRIAGED", "RESOLVED"), ("MITIGATING", "RESOLVED"),
                 ("INVESTIGATING", "TRIAGED"), ("MITIGATING", "TRIAGED"), ("RECOVERY_VERIFY", "TRIAGED"), ("RESOLVED", "INVESTIGATING"), ("DETECTED", "REOPENED")]:
        with pytest.raises(InvalidTransition) as e:
            M.check(a, b, ALL_GUARDS)
        assert e.value.code == "INVALID_TRANSITION", (a, b)


def test_false_positive_is_terminal_and_resolved_only_reopens():
    assert M.allowed("FALSE_POSITIVE") == () and M.allowed("RESOLVED") == ("REOPENED",) and M.terminal == ("FALSE_POSITIVE",)


def test_active_states_can_all_be_marked_false_positive_and_resolved_cannot():
    assert set(M.active) == {"DETECTED", "ACKNOWLEDGED", "TRIAGED", "INVESTIGATING", "MITIGATING", "RECOVERY_VERIFY", "REOPENED"}
    assert "RESOLVED" not in M.active


def test_unknown_status_is_rejected():
    for a, b in [("BOGUS", "DETECTED"), ("DETECTED", "BOGUS")]:
        with pytest.raises(InvalidTransition) as e:
            M.check(a, b)
        assert e.value.code == "UNKNOWN_STATUS"


def test_error_message_lists_what_is_allowed():
    with pytest.raises(InvalidTransition) as e:
        M.check("DETECTED", "RESOLVED")
    assert "ACKNOWLEDGED" in e.value.message and e.value.from_status == "DETECTED" and e.value.to_status == "RESOLVED"


def test_initial_state_is_detected():
    assert M.initial == "DETECTED"


# ---- configuration integrity (a bad data file must fail loudly at load time)
def _write(tmp_path, mutate):
    d = json.loads(open(M and __import__("ii_shared").contracts.shared_dir().joinpath("constants/incident_state_machine.json")).read())
    mutate(d); p = tmp_path / "sm.json"; p.write_text(json.dumps(d)); return str(p)


def test_config_with_status_missing_from_contract_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="contract enum"):
        load_machine(_write(tmp_path, lambda d: d["transitions"].pop("REOPENED")))


def test_config_with_unreachable_status_is_rejected(tmp_path):
    def m(d): d["transitions"]["RESOLVED"] = []; d["guards"].pop("RESOLVED->REOPENED")
    with pytest.raises(ValueError, match="unreachable"):
        load_machine(_write(tmp_path, m))


def test_config_with_guard_on_nonexistent_transition_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="guard"):
        load_machine(_write(tmp_path, lambda d: d["guards"].update({"DETECTED->RESOLVED": "x"})))


# ---- priority helpers
@pytest.mark.parametrize("p,m", [("HIGH", 10), ("MEDIUM", 30), ("LOW", 120)])
def test_response_targets(p, m):
    assert response_target_minutes(p) == m


def test_deadline_is_detection_plus_target():
    t = datetime(2026, 10, 3, 8, 0, tzinfo=timezone.utc)
    assert response_deadline(t, "HIGH") == datetime(2026, 10, 3, 8, 10, tzinfo=timezone.utc) and response_deadline(t, "LOW") == datetime(2026, 10, 3, 10, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("sev,p", [("critical", "HIGH"), ("high", "HIGH"), ("medium", "MEDIUM"), ("low", "LOW")])
def test_provisional_priority_is_explained_and_flagged(sev, p):
    prio, why = provisional_priority(sev)
    assert prio == p and "provisional" in why[0] and sev in why[0]
