"""Stage 3 - baseline + z-score anomaly detection + engine episodes + golden event."""
import json, os, random, shutil, subprocess, time
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest
from ii_intel import contracts
from ii_intel.anomaly import AnomalyEngine, ZScoreDetector, build_event, compute_baseline, load_config
from ii_intel.anomaly.golden import build_golden_event
from ii_intel.contracts import ContractViolation
from ii_intel.telemetry import ServiceResolver, TelemetryStore

ROOT = Path(__file__).resolve().parents[2]
T0 = datetime(2026, 10, 3, 8, 0, 0, tzinfo=timezone.utc)
SVC, LAT, STEP = "ii-product-service", "request_latency_ms", 15
ts = lambda i: (T0 + timedelta(seconds=STEP * i)).isoformat().replace("+00:00", "Z")


def mk_store(svc=SVC):
    return TelemetryStore(ServiceResolver({svc, "ii-frontend"}), clock=lambda: T0 + timedelta(days=2))


def feed(store, values, metric=LAT, start=0, labels=None, source="application", unit=None, svc=SVC):
    for i, v in enumerate(values, start):
        r = store.ingest_raw({"service_id": svc, "metric": metric, "value": v, "timestamp": ts(i), "labels": labels or {"route": "*"}, "source": source, **({"unit": unit} if unit else {})})
        assert r.status == "ACCEPTED", r


def run(engine, store, lo, hi, key=None):
    """Evaluate at every sample time lo..hi-1; return the list of DetectionResults."""
    key = key or store.series_keys()[0]
    return [engine.evaluate_series(key, ts(i)) for i in range(lo, hi)]


alt = lambda n, a=110.0, b=130.0: [a if i % 2 == 0 else b for i in range(n)]       # mean 120, std ~10.1


# ================================================================== baseline
def pts(values):
    s = mk_store(); feed(s, values); return list(s.window(SVC, LAT, ts(0), ts(10000)).points)


def _span(p):
    return (p[0].timestamp, p[-1].timestamp) if p else ("", "")


def base(values, **kw):
    cfg = load_config(); p = pts(values)
    return compute_baseline(p, *_span(p), min_samples=kw.get("min_samples", cfg["min_samples"]), epsilon_rel=cfg["epsilon_rel"], epsilon_abs=cfg["epsilon_abs"])


def test_baseline_stable_series():
    b = base([100.0] * 20)
    assert (b.mean, b.std, b.sample_count) == (100.0, 0.0, 20)


def test_baseline_known_statistics():
    b = base(alt(40))
    assert b.mean == pytest.approx(120.0) and b.std == pytest.approx(10.0 * (40 / 39) ** 0.5)


def test_baseline_rising_and_falling_series_have_expected_means():
    assert base([float(i) for i in range(10, 30)]).mean == pytest.approx(19.5)
    assert base([float(i) for i in range(30, 10, -1)]).mean == pytest.approx(20.5)


def test_baseline_noisy_series_is_deterministic():
    rng = random.Random(7); v = [120 + rng.gauss(0, 8) for _ in range(100)]
    assert base(v) == base(v) and base(v).std > 0


def test_baseline_independent_of_arrival_order():
    v = alt(30); s1, s2 = mk_store(), mk_store(); feed(s1, v)
    for i in random.Random(3).sample(range(30), 30): s2.ingest_raw({"service_id": SVC, "metric": LAT, "value": v[i], "timestamp": ts(i), "labels": {"route": "*"}})
    cfg = load_config(); a, b = (list(s.window(SVC, LAT, ts(0), ts(99)).points) for s in (s1, s2))
    kw = dict(min_samples=10, epsilon_rel=cfg["epsilon_rel"], epsilon_abs=cfg["epsilon_abs"])
    assert compute_baseline(a, "x", "y", **kw) == compute_baseline(b, "x", "y", **kw)


@pytest.mark.parametrize("n,ok", [(0, False), (9, False), (10, True), (11, True)])
def test_minimum_sample_count_boundary(n, ok):
    assert (base(alt(n)) is not None) == ok


def test_zero_std_uses_epsilon_floor_never_zero():
    b = base([100.0] * 20)
    assert b.floored and b.effective_std == pytest.approx(5.0)                       # epsilon_rel 5% of mean
    z = base([0.0] * 20); assert z.floored and z.effective_std == load_config()["epsilon_abs"]


def test_empty_window_has_no_baseline():
    assert base([]) is None


# ================================================================== detector: normal data -> no anomalies
@pytest.mark.parametrize("seed", [1, 2, 3])
def test_normal_noise_never_alerts_with_default_config(seed):
    s, rng = mk_store(), random.Random(seed)
    feed(s, [120 + rng.gauss(0, 8) for _ in range(1000)])
    results = run(AnomalyEngine(s), s, 0, 1000)
    assert sum(r.status == "ANOMALY" for r in results) == 0
    assert sum(r.status == "NORMAL" for r in results) > 900                          # and it really did evaluate, not just abstain


def test_false_positive_rate_with_single_sample_confirmation_is_small_and_reported():
    cfg = {**load_config(), "breach_confirmations": 1}; fp = n = 0
    for seed in (11, 12, 13):
        s, rng = mk_store(), random.Random(seed); feed(s, [120 + rng.gauss(0, 8) for _ in range(1000)])
        eng = AnomalyEngine(s, config=cfg)
        res = run(eng, s, 0, 1000)
        fp += sum(r.status == "ANOMALY" for r in res); n += sum(r.status in ("NORMAL", "ANOMALY", "ONGOING", "RECOVERED") for r in res)
    print(f"\nFP (confirm=1): {fp} anomaly episodes over {n} evaluations")
    assert fp / n < 0.005


def test_gradual_drift_inside_noise_is_not_flagged_known_limitation():
    """z-score cannot see slow trends (F15 needs the rate-of-change detector). Documented, asserted, not hidden."""
    s = mk_store(); feed(s, [100 + 0.05 * i + (3 if i % 2 else -3) for i in range(300)])
    assert not any(r.status == "ANOMALY" for r in run(AnomalyEngine(s), s, 0, 300))


def test_improvement_in_bad_direction_up_metric_is_not_an_anomaly():
    s = mk_store(); feed(s, alt(40) + [20.0] * 6)                                    # latency collapses: good news
    assert not any(r.status == "ANOMALY" for r in run(AnomalyEngine(s), s, 0, 46))


# ================================================================== detector: abnormal data -> anomalies
def test_step_change_detected_after_exactly_confirmation_count_samples():
    s = mk_store(); feed(s, alt(40) + [850.0] * 6)
    res = run(AnomalyEngine(s), s, 38, 46)
    first = next(i for i, r in zip(range(38, 46), res) if r.status == "ANOMALY")
    assert first == 41                                                               # step starts at 40; 2 confirmations => detected at 41
    a = res[first - 38].anomaly
    assert a.severity == "critical" and a.deviation > 50 and a.observed_value == 850.0 and a.expected_value == pytest.approx(120, abs=1)


def test_spec_example_like_deviation_maps_to_high_severity():
    s = mk_store(); feed(s, alt(40) + [182.0, 182.0])
    a = next(r.anomaly for r in run(AnomalyEngine(s), s, 39, 42) if r.anomaly)
    assert 6.0 <= a.deviation < 10 and a.severity == "high"


@pytest.mark.parametrize("z,sev", [(3.0, "low"), (4.4, "low"), (4.5, "medium"), (5.9, "medium"), (6.0, "high"), (9.9, "high"), (10.0, "critical"), (-12, "critical")])
def test_severity_bands(z, sev):
    assert ZScoreDetector().severity(z) == sev


def test_single_spike_ignored_by_default_but_caught_with_one_confirmation():
    s = mk_store(); feed(s, alt(40) + [850.0] + alt(5))
    assert not any(r.status == "ANOMALY" for r in run(AnomalyEngine(s), s, 38, 46))
    eng1 = AnomalyEngine(s, config={**load_config(), "breach_confirmations": 1})
    assert any(r.status == "ANOMALY" for r in run(eng1, s, 38, 46))


def test_constant_series_then_jump_is_detected_without_division_by_zero():
    s = mk_store(); feed(s, [100.0] * 30 + [150.0, 150.0])
    r = [x for x in run(AnomalyEngine(s), s, 29, 32) if x.anomaly][0]
    assert r.baseline.std == 0 and r.baseline.floored and r.anomaly.deviation == pytest.approx(10.0) and "floored" in r.anomaly.reason


def test_constant_series_tiny_change_below_absolute_guard_is_normal():
    s = mk_store(); feed(s, [100.0] * 30 + [103.0] * 4)                              # z=0.6 anyway, but also < min_abs_deviation
    assert not any(r.status == "ANOMALY" for r in run(AnomalyEngine(s), s, 29, 34))


def test_min_abs_deviation_guard_blocks_statistically_huge_but_trivial_change():
    s = mk_store(); feed(s, [0.0] * 30 + [0.01, 0.01, 0.01], metric="error_rate")    # z = huge (floor 1e-6) but 1% < 2% guard
    assert not any(r.status == "ANOMALY" for r in run(AnomalyEngine(s), s, 29, 33))
    s2 = mk_store(); feed(s2, [0.0] * 30 + [0.4, 0.4], metric="error_rate")
    assert any(r.status == "ANOMALY" for r in run(AnomalyEngine(s2), s2, 29, 32))


def test_bad_direction_down_for_probe_success():
    s = mk_store(); feed(s, [1] * 20 + [0, 0], metric="probe_success", source="probe", unit="bool")
    a = next(r.anomaly for r in run(AnomalyEngine(s), s, 19, 22) if r.anomaly)
    assert a.observed_value == 0 and a.expected_value == 1.0 and a.deviation < 0 and "below" in a.reason and a.severity == "critical"


def test_bad_direction_both_for_request_count_and_unregistered_metrics():
    s = mk_store(); feed(s, [100.0, 104.0] * 15 + [10.0, 10.0], metric="request_count")
    assert any(r.status == "ANOMALY" for r in run(AnomalyEngine(s), s, 29, 32))      # traffic collapse
    s2 = mk_store(); feed(s2, alt(30, 0.4, 0.6) + [0.01, 0.01], metric="cache_hit_ratio", unit="ratio")
    assert any(r.status == "ANOMALY" for r in run(AnomalyEngine(s2), s2, 29, 32))


# ================================================================== missing data
def test_insufficient_baseline_is_reported_not_silently_normal():
    s = mk_store(); feed(s, alt(5) + [850.0, 850.0])
    r = run(AnomalyEngine(s), s, 5, 7)
    assert [x.status for x in r] == ["INSUFFICIENT_BASELINE"] * 2 and "minimum" in r[0].detail


def test_no_data_in_evaluation_window_is_reported():
    s = mk_store(); feed(s, alt(40))
    r = AnomalyEngine(s).evaluate_series(s.series_keys()[0], ts(200))                # 2+ minutes after the last sample
    assert r.status == "NO_DATA" and "missing" in r.detail


def test_gap_in_baseline_still_works_if_enough_samples_remain():
    s = mk_store(); feed(s, alt(15)); feed(s, alt(15) + [850.0, 850.0], start=30)    # 15-sample hole
    assert any(r.status == "ANOMALY" for r in run(AnomalyEngine(s), s, 44, 47))


# ================================================================== engine: episodes
def test_one_anomaly_per_episode_then_ongoing_then_recovered():
    s = mk_store(); feed(s, alt(40) + [850.0] * 8 + alt(8, 118, 122))
    st = [r.status for r in run(AnomalyEngine(s), s, 40, 56)]
    assert st.count("ANOMALY") == 1 and "ONGOING" in st and st.count("RECOVERED") == 1
    assert st.index("ANOMALY") < st.index("ONGOING") < st.index("RECOVERED")


def test_long_incident_cannot_normalise_itself_because_baseline_is_frozen():
    """850ms for 25 minutes (> the 600s baseline window): an adaptive baseline would learn it. Ours must not."""
    n_bad = 100
    s = mk_store(); feed(s, alt(40) + [850.0] * n_bad)
    res = run(AnomalyEngine(s), s, 40, 40 + n_bad)
    assert res[-1].status == "ONGOING" and res[-1].baseline.mean == pytest.approx(120, abs=1)
    naive = AnomalyEngine(s, config={**load_config(), "clear_confirmations": 10 ** 9})   # sanity: still ongoing, never recovered
    assert all(r.status != "RECOVERED" for r in run(naive, s, 40, 40 + n_bad))
    # contrast: a FRESH engine (no episode state) started deep inside the incident sees 850 as its normal
    fresh = AnomalyEngine(s).evaluate_series(s.series_keys()[0], ts(40 + n_bad - 1))
    assert fresh.status == "NORMAL"                                                  # why episode state matters; documented limitation


def test_second_episode_gets_new_id_and_baseline_excludes_first_episode():
    s = mk_store()
    feed(s, alt(40) + [850.0] * 6 + alt(30) + [850.0] * 6)
    eng = AnomalyEngine(s); res = run(eng, s, 40, 82)
    anomalies = [r.anomaly for r in res if r.anomaly]
    assert len(anomalies) == 2 and anomalies[0].anomaly_id != anomalies[1].anomaly_id
    assert anomalies[1].baseline.mean == pytest.approx(120, abs=2) and anomalies[1].baseline.std < 15     # first incident not learned


def test_series_are_independent_per_label_set():
    s = mk_store(); feed(s, alt(40) + [850.0] * 4, labels={"route": "/a"}); feed(s, alt(44), labels={"route": "/b"})
    eng = AnomalyEngine(s); keys = s.series_keys()
    out = {dict(k[2])["route"]: [eng.evaluate_series(k, ts(i)).status for i in range(40, 44)] for k in keys}
    assert "ANOMALY" in out["/a"] and set(out["/b"]) == {"NORMAL"}


def test_evaluation_must_be_chronological():
    s = mk_store(); feed(s, alt(40)); eng = AnomalyEngine(s); k = s.series_keys()[0]
    eng.evaluate_series(k, ts(30))
    with pytest.raises(ValueError):
        eng.evaluate_series(k, ts(20))


def test_replay_is_deterministic_same_ids_same_event():
    ev = []
    for _ in range(2):
        s = mk_store(); feed(s, alt(40) + [850.0] * 4); ev.append(build_event(next(r.anomaly for r in run(AnomalyEngine(s), s, 40, 44) if r.anomaly)))
    assert ev[0] == ev[1]


def test_simulated_source_propagates_to_anomaly_provenance():
    s = mk_store(); feed(s, alt(40) + [850.0] * 3, source="simulation")
    a = next(r.anomaly for r in run(AnomalyEngine(s), s, 40, 43) if r.anomaly)
    assert a.provenance == "simulated" and build_event(a)["payload"]["provenance"] == "simulated"


def test_evidence_refs_point_at_real_stored_metrics():
    s = mk_store(); feed(s, alt(40) + [850.0] * 3)
    a = next(r.anomaly for r in run(AnomalyEngine(s), s, 40, 43) if r.anomaly)
    stored = {p.metric_id: p for p in s.window(SVC, LAT, ts(0), ts(999)).points}
    assert len(a.evidence_refs) == 2 and all(stored[r].value == 850.0 for r in a.evidence_refs)


# ================================================================== events + golden
def test_golden_event_matches_committed_file_and_validates():
    committed = json.loads((ROOT / "shared/contracts/examples/golden/anomaly_detected.golden.json").read_text())
    assert build_golden_event() == committed
    contracts.validate_event(committed)
    p = committed["payload"]
    assert p["severity"] == "high" and p["reason"] and p["evidence_refs"] and p["baseline"]["sample_count"] >= load_config()["min_samples"]


def test_event_id_is_deterministic_from_anomaly_id_for_idempotent_redelivery():
    e1, e2 = build_golden_event(), build_golden_event()
    assert e1["event_id"] == e2["event_id"] and e1["payload"]["anomaly_id"] == e2["payload"]["anomaly_id"]


def test_tampered_golden_fails_contract():
    ev = build_golden_event(); ev["payload"]["severity"] = "catastrophic"
    with pytest.raises(ContractViolation):
        contracts.validate_event(ev)
    ev = build_golden_event(); ev["payload"].pop("reason")
    with pytest.raises(ContractViolation):
        contracts.validate_event(ev)


def test_confidence_is_bounded_and_grows_with_deviation_and_sample_count():
    d, s = ZScoreDetector(), mk_store(); feed(s, alt(40)); p = list(s.window(SVC, LAT, ts(0), ts(99)).points)
    cfg = load_config(); big = compute_baseline(p, "a", "b", min_samples=10, epsilon_rel=.05, epsilon_abs=1e-6)
    small = compute_baseline(p[:10], "a", "b", min_samples=10, epsilon_rel=.05, epsilon_abs=1e-6)
    assert 0.5 <= d.confidence(3.0, big) < d.confidence(6.0, big) < d.confidence(12, big) <= 0.99
    assert d.confidence(6.0, small) < d.confidence(6.0, big)


# ================================================================== real signal: real process -> probe -> detector
@pytest.mark.skipif(not (shutil.which("node") and shutil.which("npm")), reason="node/npm not available")
def test_real_frontend_process_killed_becomes_an_anomaly(tmp_path):
    """A REAL Nimbus process is probed over real HTTP, then stopped. Sample TIMESTAMPS are virtual (15s apart) so the
    test runs in seconds; the probe results themselves are real."""
    from ii_intel.telemetry.sources.probe import probe_http
    import socket, urllib.request
    shutil.copytree(ROOT / "apps/nimbus-store/services/frontend", tmp_path / "fe"); subprocess.run(["npm", "ci", "--silent"], cwd=tmp_path / "fe", check=True, capture_output=True)
    with socket.socket() as sk: sk.bind(("127.0.0.1", 0)); port = sk.getsockname()[1]
    p = subprocess.Popen(["node", "server.js"], cwd=tmp_path / "fe", env={**os.environ, "PORT": str(port)}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1); break
        except Exception: time.sleep(0.2)
    store, i = mk_store("ii-frontend"), 0
    vclock = lambda: T0 + timedelta(seconds=STEP * i)
    def probe_once():
        nonlocal i
        for raw in probe_http("ii-frontend", f"http://127.0.0.1:{port}/health", 1, vclock): assert store.ingest_raw(raw).status == "ACCEPTED"
        i += 1
    try:
        for _ in range(15): probe_once()
        p.terminate(); p.wait(5)
        for _ in range(4): probe_once()
    finally:
        if p.poll() is None: p.kill()
    key = next(k for k in store.series_keys() if k[1] == "probe_success"); eng = AnomalyEngine(store)
    res = [eng.evaluate_series(key, ts(j)) for j in range(15, 19)]
    a = next(r.anomaly for r in res if r.anomaly)
    assert a.service_id == "ii-frontend" and a.metric == "probe_success" and a.observed_value == 0 and a.expected_value == 1.0 and a.provenance == "observed"
    assert [r.status for r in res].index("ANOMALY") == 1                              # 2nd consecutive failed probe confirms it
    contracts.validate_event(build_event(a))
