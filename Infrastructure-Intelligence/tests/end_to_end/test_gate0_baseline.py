"""GATE 0 - MVP baseline replay test.

Replays the MVP's own scripts (unmodified compare_snapshots.py / correlation.py and
the Nimbus frontend server) against the RECORDED healthy/failure snapshot pair.

What this proves:   the workflow  snapshot pair -> compare -> topology_change_event
                    -> correlation -> correlation_graph -> Infrastructure API
                    reproduces the recorded outputs exactly, without Docker.
What it can't prove: live Docker behaviour (see docs/integration/gate0.md - those
                    items are attested by the project owner, not by this test).
"""
import json, os, shutil, socket, subprocess, sys, time, urllib.request, urllib.error
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / "tests" / "fixtures" / "recorded_mvp"
AGENT = ROOT / "agents" / "discovery-agent" / "agent"
FRONTEND = ROOT / "apps" / "nimbus-store" / "services" / "frontend"
HEALTHY, FAILURE = "topology_20260906_192430.json", "topology_20260906_192653.json"


def load(p):
    return json.loads(Path(p).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def run_dir(tmp_path_factory):
    """Scratch copy of the agent so the repo tree is never written to."""
    d = tmp_path_factory.mktemp("gate0")
    shutil.copytree(AGENT, d / "agent", ignore=shutil.ignore_patterns("output", "__pycache__"))
    (d / "agent" / "output").mkdir()
    return d / "agent"


def test_recorded_pair_classified_by_content():
    h, f = load(FIX / "snapshots" / HEALTHY), load(FIX / "snapshots" / FAILURE)
    assert (len(h["nodes"]), len(h["edges"])) == (5, 2)
    assert (len(f["nodes"]), len(f["edges"])) == (3, 0)
    assert {n["name"] for n in h["nodes"]} - {n["name"] for n in f["nodes"]} == {"ii-postgres", "ii-product-service"}


def test_compare_matches_recorded_event(run_dir):
    snaps = FIX / "snapshots"
    r = subprocess.run([sys.executable, "compare_snapshots.py", str(snaps / HEALTHY), str(snaps / FAILURE)],
                       cwd=run_dir, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    produced, recorded = load(run_dir / "output" / "topology_change_event.json"), load(FIX / "topology_change_event.json")
    assert produced["change_detected"] is True
    assert produced["changes"] == recorded["changes"]


def test_correlation_matches_recorded_graph(run_dir):
    """MVP contract: correlation.py <HEALTHY snapshot> <event> -> byte-identical graph."""
    snaps = FIX / "snapshots"
    r = subprocess.run([sys.executable, "correlation.py", str(snaps / HEALTHY), str(run_dir / "output" / "topology_change_event.json")],
                       cwd=run_dir, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert load(run_dir / "output" / "correlation_graph.json") == load(FIX / "correlation_graph.json")


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); return s.getsockname()[1]


@pytest.fixture(scope="module")
def frontend_server(tmp_path_factory, run_dir):
    if not shutil.which("node") or not shutil.which("npm"):
        pytest.skip("node/npm not available")
    work = tmp_path_factory.mktemp("fe")
    shutil.copytree(FRONTEND, work / "fe")
    subprocess.run(["npm", "ci", "--silent"], cwd=work / "fe", check=True, capture_output=True)
    data = work / "data"; data.mkdir()
    shutil.copy(run_dir / "output" / "correlation_graph.json", data / "correlation_graph.json")
    port = _free_port()
    env = dict(os.environ, PORT=str(port), DISCOVERY_OUTPUT_DIR=str(data), API_GATEWAY_PUBLIC_URL="http://localhost:8080")
    proc = subprocess.Popen(["node", "server.js"], cwd=work / "fe", env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    for _ in range(50):
        try: urllib.request.urlopen(base + "/infrastructure.html", timeout=1); break
        except Exception: time.sleep(0.2)
    yield base, data
    proc.terminate(); proc.wait(timeout=5)


def test_infrastructure_api_serves_correlation(frontend_server):
    base, _ = frontend_server
    with urllib.request.urlopen(base + "/api/correlation") as r:
        assert r.status == 200
        assert json.loads(r.read()) == load(FIX / "correlation_graph.json")
    with urllib.request.urlopen(base + "/infrastructure.html") as r:
        assert r.status == 200


def test_infrastructure_api_reports_no_data_when_missing(frontend_server):
    base, data = frontend_server
    f = data / "correlation_graph.json"; backup = f.read_bytes(); f.unlink()
    try:
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(base + "/api/correlation")
        assert e.value.code == 404 and json.loads(e.value.read())["status"] == "no_data"
    finally:
        f.write_bytes(backup)
