"""Stage 21 - traceability. The spec lists the test layers and the edge cases the suite must cover. This pins WHERE each is covered: every named test must exist (a renamed or deleted
test breaks this file), and every layer must contain tests. It does not prove the tests are good - mutation checks do that - it stops coverage from silently rotting."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
SRC = {p: p.read_text(errors="ignore") for p in TESTS.rglob("test_*.py")}
DEFS = {m for t in SRC.values() for m in re.findall(r"^\s*def (test_\w+)\(", t, re.M)}

EDGE_CASES = {
    "missing telemetry": ["test_missing_telemetry_is_reported_as_missing_not_normal", "test_stale_telemetry_missing_items_flow_into_missing_evidence"],
    "stale topology": ["test_stale_topology_is_flagged_and_lowers_confidence", "test_stale_topology_blocks_confident_by_rule_not_only_by_the_penalty"],
    "duplicate events": ["test_duplicate_event_ingest_is_stored_and_broadcast_once", "test_redelivery_same_event_and_same_evidence_new_event_are_noops"],
    "out-of-order events": ["test_out_of_order_arrival_is_stored_in_timestamp_order", "test_client_drops_duplicate_events_and_recovers_from_a_gap_on_the_wire"],
    "simultaneous failures": ["test_two_simultaneous_failures_stay_two_separate_incidents"],
    "two responders, same incident": ["test_two_responders_writing_one_incident_concurrently_lose_and_duplicate_nothing", "test_two_responders_racing_one_status_change_exactly_one_wins_and_the_loser_sees_the_truth"],
    "stale version conflicts": ["test_stale_version_409_with_current_version", "test_concurrent_transitions_same_expected_version_exactly_one_wins"],
    "Redis unavailable": ["test_redis_outage_never_breaks_or_loses_durable_changes_and_clients_recover_via_db_poll", "test_browser_survives_redis_outage_then_reconnect_catches_up"],
    "API restart during active incident": ["test_api_restart_during_an_active_incident_loses_nothing_and_continues_the_sequence", "test_restart_fails_unfinished_runs_but_an_active_run_survives_and_can_still_be_recovered"],
    "reconnect": ["test_reconnect_from_every_possible_cursor_returns_exactly_the_missing_suffix", "test_reconnect_storm_during_a_stream_of_writes_never_misses_or_duplicates"],
    "partial recovery": ["test_a_partial_recovery_scenario_is_recorded_as_not_verified_and_that_is_the_expected_pass", "test_partial_recovery_f50_counts_as_expected_not_as_verified"],
    "regression after resolution": ["test_regression_reopen_lifecycle_is_explicit_auditable_and_never_rewrites_history", "test_a_fault_that_returns_after_mitigation_is_reported_as_regressed_even_if_it_also_never_settled"],
    "invalid scenario parameters": ["test_invalid_or_out_of_bounds_parameters_are_400_audited_and_store_nothing"],
    "expired action": ["test_an_expired_action_becomes_a_follow_up_naming_the_action"],
    "unauthorized action": ["test_only_an_admin_can_start_or_recover_and_service_roles_cannot", "test_the_machine_role_cannot_reach_human_or_privileged_operations", "test_db_refuses_self_approval_for_risky_actions_and_wrong_policy"],
    "invalid state transition": ["test_invalid_transition_409_with_details_and_no_change", "test_raw_sql_cannot_make_an_illegal_status_change", "test_random_transition_walks_never_break_an_invariant"],
    "unsupported AI claim": ["test_unsupported_claims_and_invented_actions_are_rejected_and_confidence_cannot_be_raised", "test_GATE_C_negative_unsupported_hypothesis_is_rejected_and_nothing_is_applied"],
}

LAYERS = {   # layer -> (path glob under tests/, minimum number of tests)
    "unit / contract": ("contract/test_*.py", 10), "integration": ("integration/test_*.py", 500), "end-to-end": ("end_to_end/test_*.py", 1), "scenario": ("scenarios/test_*.py", 10),
    "security": ("security/test_*.py", 12), "recovery": ("integration/test_recovery_gate_f.py", 10), "realtime": ("integration/test_realtime.py", 5), "reconnect": ("integration/test_reconnect.py", 5),
    "replay": ("integration/test_replay.py", 5), "evaluation": ("integration/test_evaluation.py", 10), "hardening": ("integration/test_hardening.py", 3),
}


def count(glob):
    return sum(len(re.findall(r"^\s*def test_", t, re.M)) for p, t in SRC.items() if p.relative_to(TESTS).match(glob))


def test_every_required_edge_case_is_pinned_to_tests_that_exist():
    missing = {case: [n for n in names if n not in DEFS] for case, names in EDGE_CASES.items()}
    assert not {k: v for k, v in missing.items() if v}, missing
    assert len(EDGE_CASES) == 17                                                           # the spec's list of edge cases has 17 entries (Stage 21)


def test_every_required_layer_has_tests():
    short = {name: (count(g), n) for name, (g, n) in LAYERS.items() if count(g) < n}
    assert not short, short
