"""Stage 24 - documentation, clean-machine setup and the automated demo.
The docs make promises (links resolve, commands exist, numbers match the measured evaluation, the copy-paste curl sequence works); these tests keep them true.
The demo script is run for real as a subprocess, against both its own private server and an already running server."""
import json, os, re, subprocess, sys, time
from pathlib import Path

import psycopg
import pytest
from api_helpers import ROOT, TOK
from conftest import ADMIN_URL
from test_ui import live  # noqa: F401

DOCS = [ROOT / "README.md"] + sorted((ROOT / "docs").rglob("*.md"))
GUIDES = [ROOT / "README.md", ROOT / "docs/COMPLETION_REPORT.md", ROOT / "docs/SETUP.md", ROOT / "docs/DEMO.md", ROOT / "docs/TROUBLESHOOTING.md", ROOT / "docs/API.md", ROOT / "docs/architecture/OVERVIEW.md"]
ENV = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "NO_COLOR": "1"}


def demo_dbs():
    with psycopg.connect(ADMIN_URL, autocommit=True) as c:
        return sorted(r[0] for r in c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'ii_demo_%'").fetchall())


def run(args, timeout=240, **kw):
    return subprocess.run(args, cwd=ROOT, env={**ENV, **kw.pop("env", {})}, capture_output=True, text=True, timeout=timeout, **kw)


# ================================================================= documentation integrity
def test_all_the_guides_exist_and_are_linked_from_the_readme():
    readme = (ROOT / "README.md").read_text()
    for g in GUIDES[1:]: assert g.exists() and str(g.relative_to(ROOT)) in readme, g
    for must in ("make demo", "scripts/setup/bootstrap.sh", "What is real and what is simulated", "Free-tier rule"): assert must in readme, must


def test_every_relative_markdown_link_resolves():
    bad = []
    for f in DOCS:
        for target in re.findall(r"\[[^\]]*\]\(([^)\s]+)\)", f.read_text()):
            if re.match(r"^(https?:|mailto:|#)", target): continue
            path = target.split("#")[0]
            if path and not (f.parent / path).resolve().exists(): bad.append(f"{f.relative_to(ROOT)} -> {target}")
    assert bad == [], bad


def test_every_make_target_and_script_the_guides_mention_exists():
    mk = (ROOT / "Makefile").read_text()
    targets = set(re.findall(r"^([a-zA-Z0-9_-]+):", mk, re.M))
    bad = []
    for f in GUIDES:
        text = f.read_text()
        for t in re.findall(r"`make ([a-z0-9-]+)", text) + re.findall(r"^\s*make ([a-z0-9-]+)", text, re.M):
            if t not in targets: bad.append((f.name, "make " + t))
        for s in re.findall(r"\b(scripts/(?:setup|demo|test)/[A-Za-z0-9_./-]+\.(?:sh|py))", text):
            if not (ROOT / s).exists(): bad.append((f.name, s))
    assert bad == [], bad


def test_every_endpoint_in_the_openapi_file_is_documented_in_the_api_guide():
    spec, guide = json.loads((ROOT / "docs/contracts/openapi.json").read_text()), (ROOT / "docs/API.md").read_text()
    missing = [f"{m.upper()} {p}" for p, ms in spec["paths"].items() for m in ms if m.lower() in ("get", "post", "patch", "put", "delete") and f"| {m.upper()} | `{p}` |" not in guide]
    assert missing == [], missing


def test_numbers_quoted_in_the_readme_match_the_measured_evaluation_docs():
    readme, ev = (ROOT / "README.md").read_text(), (ROOT / "docs/evaluation/README.md").read_text()
    m = re.search(r"(\d+) PASS, (\d+) PARTIAL, (\d+) FAIL; the right root cause ranked first in (\d+)/50; priority matched in (\d+)/50", readme)
    assert m, "the README no longer states the measured results"
    assert f"{m[1]} PASS" in ev and f"{m[2]} PARTIAL" in ev and f"{m[4]}/50" in ev and f"{m[5]}/50" in ev, (m.groups(), "docs/evaluation/README.md disagrees")
    topo = json.loads((ROOT / "scenarios/world.json").read_text()) if (ROOT / "scenarios/world.json").exists() else None
    assert topo is not None and len(json.loads((ROOT / "scenarios/registry.json").read_text())["scenarios"]) == 50


def test_every_environment_variable_the_docs_name_is_real():
    src = "".join(p.read_text() for d in ("services", "tests") for p in (ROOT / d).rglob("*.py")) + (ROOT / ".env.example").read_text() + "".join(p.read_text() for p in (ROOT / "scripts").rglob("*") if p.is_file() and p.suffix in (".py", ".sh"))
    ghost = sorted({v for f in GUIDES for v in re.findall(r"\b(II_[A-Z_]+)\b", f.read_text()) if v not in src and not v.endswith("_")})
    assert ghost == [], ghost


def test_decisions_for_the_ui_stage_are_recorded():
    d = (ROOT / "docs/architecture/DECISIONS.md").read_text()
    for n in (148, 149, 150, 151): assert f"**D-{n} " in d


# ================================================================= bootstrap script
def test_bootstrap_script_is_valid_documents_its_options_and_rejects_unknown_ones():
    sh = ROOT / "scripts/setup/bootstrap.sh"
    assert subprocess.run(["bash", "-n", str(sh)], capture_output=True).returncode == 0 and os.access(sh, os.X_OK)
    h = run(["bash", str(sh), "--help"]); assert h.returncode == 0 and "--check" in h.stdout and "--docker-postgres" in h.stdout and "--with-browser" in h.stdout
    bad = run(["bash", str(sh), "--nonsense"]); assert bad.returncode == 2 and "unknown option" in bad.stdout


def test_bootstrap_check_reports_each_prerequisite_and_changes_nothing():
    before = {p: p.stat().st_mtime for p in (ROOT / ".env.example", ROOT / "requirements-dev.txt")}
    existed = (ROOT / ".env").exists()
    r = run(["bash", str(ROOT / "scripts/setup/bootstrap.sh"), "--check"])
    out = re.sub(r"\x1b\[[0-9;]*m", "", r.stdout)
    for section in ("Python 3.12+", "Python packages", "Configuration", "PostgreSQL 16", "Result"): assert section in out, section
    assert "reachable at 127.0.0.1:5432" in out or "not reachable" in out                           # it tells the truth either way
    assert (ROOT / ".env").exists() == existed and all(p.stat().st_mtime == t for p, t in before.items())
    assert r.returncode in (0, 1)


def test_bootstrap_fails_loudly_with_a_useful_message_when_python_is_too_old(tmp_path):
    fake = tmp_path / "py"; fake.write_text("#!/bin/sh\nif [ \"$1\" = \"--version\" ]; then echo Python 3.9.0; exit 0; fi\nexit 1\n"); fake.chmod(0o755)
    r = run(["bash", str(ROOT / "scripts/setup/bootstrap.sh"), "--check", "--no-db"], env={"PYTHON": str(fake)})
    out = re.sub(r"\x1b\[[0-9;]*m", "", r.stdout)
    assert r.returncode == 1 and "Python 3.12 or newer not found" in out and "not ready" in out


# ================================================================= the automated demo
def test_the_automated_demo_runs_end_to_end_on_a_private_database_and_cleans_up(tmp_path):
    before = demo_dbs(); report = tmp_path / "report.json"
    r = run([sys.executable, "scripts/demo/demo.py", "--report", str(report)], timeout=420)
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-1500:]
    rep = json.loads(report.read_text())
    assert rep["result"] == "PASS" and len(rep["checks"]) == 25 and all(c["ok"] for c in rep["checks"]), [c for c in rep["checks"] if not c["ok"]]
    assert "Result: 25/25 checks passed" in r.stdout
    for phrase in ("simulated", "OBSERVED", "predicted impact items", "RECOVERY_VERIFY", "gapless sequence", "never fed to detection"): assert phrase in r.stdout, phrase
    assert "Traceback" not in r.stdout + r.stderr and demo_dbs() == before                                 # throw-away database dropped, no leak
    assert rep["scenario"] and rep["run_id"] and rep["incident_id"]
    for f in ("README.md", "docs/DEMO.md", "docs/SETUP.md"): assert f"{len(rep['checks'])} checks" in (ROOT / f).read_text() or f"{len(rep['checks'])}/{len(rep['checks'])}" in (ROOT / f).read_text(), f   # the docs quote the real check count


def test_the_demo_can_drive_an_already_running_server_and_picks_the_requested_scenario(live, tmp_path):
    from api_helpers import K  # noqa: F401
    import urllib.request
    req = urllib.request.Request(live + "/api/scenarios", headers={"Authorization": "Bearer " + TOK["viewer"]})
    ids = [s["scenario_id"] for s in json.loads(urllib.request.urlopen(req).read())["items"]]
    report = tmp_path / "r.json"
    r = run([sys.executable, "scripts/demo/demo.py", "--url", live, "--admin-token", TOK["admin"], "--responder-token", TOK["responder"], "--viewer-token", TOK["viewer"], "--scenario", ids[1], "--report", str(report)], timeout=420)
    assert r.returncode == 0, r.stdout[-2500:] + r.stderr[-800:]
    assert json.loads(report.read_text())["scenario"] == ids[1]


def test_the_demo_fails_non_zero_and_says_why_when_the_server_refuses_it(live, tmp_path):
    r = run([sys.executable, "scripts/demo/demo.py", "--url", live, "--admin-token", "x" * 32, "--responder-token", "y" * 32, "--viewer-token", "z" * 32, "--report", str(tmp_path / "r.json")])
    assert r.returncode != 0 and "FAILED" in r.stdout + r.stderr and not (tmp_path / "r.json").exists()          # never reports success it did not get


def test_the_demo_refuses_to_start_without_all_three_tokens_in_url_mode():
    r = run([sys.executable, "scripts/demo/demo.py", "--url", "http://127.0.0.1:9", "--admin-token", "a" * 20])
    assert r.returncode != 0 and "needs --admin-token" in r.stdout + r.stderr


def test_the_demo_reports_a_missing_database_instead_of_a_traceback():
    r = run([sys.executable, "scripts/demo/demo.py", "--admin-db-url", "postgresql://ii:ii@127.0.0.1:1/postgres"], timeout=60)
    assert r.returncode != 0 and "PostgreSQL is not reachable" in r.stdout + r.stderr and "Traceback" not in r.stdout + r.stderr


# ================================================================= the copy-paste walkthrough in DEMO.md really works
def test_the_command_line_walkthrough_in_the_demo_guide_works_as_written(live):
    text = (ROOT / "docs/DEMO.md").read_text()
    block = re.search(r"## 3\. Same thing from the command line\s+```bash\n(.*?)```", text, re.S).group(1)
    for doc_tok, role in (("viewer-dev-token-000000", "viewer"), ("admin-dev-token-00000", "admin")): block = block.replace(doc_tok, TOK[role])
    script = "set -e\n" + block.replace("http://127.0.0.1:8000", live)
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=120, env=ENV)
    assert r.returncode == 0, r.stdout[-1500:] + r.stderr[-1500:]
    assert "gapless True" in r.stdout and "matches live True" in r.stdout and '"hypothesis_id"' in r.stdout and '"observed_impact"' in r.stdout


def test_the_documented_dev_tokens_match_the_demo_server_script():
    sh, guide = (ROOT / "scripts/demo/run_ui_server.sh").read_text(), (ROOT / "docs/DEMO.md").read_text()
    for t in ("viewer-dev-token-000000", "resp-dev-token-000000", "admin-dev-token-00000", "svc-dev-token-0000000"): assert t in sh, t
    for t in ("viewer-dev-token-000000", "resp-dev-token-000000", "admin-dev-token-00000", "svc-dev-token-0000000"): assert t in guide, t


def test_completion_report_has_all_23_points_and_its_scenario_table_matches_the_measured_status():
    rep = (ROOT / "docs/COMPLETION_REPORT.md").read_text()
    heads = re.findall(r"^## (\d+)\. ", rep, re.M)
    assert heads == [str(i) for i in range(1, 24)], heads
    status = {}
    for l in (ROOT / "docs/scenarios/STATUS.md").read_text().splitlines():
        c = [x.strip() for x in l.strip("|").split("|")]
        if re.match(r"F\d\d$", c[0]): status[c[0]] = (c[3], c[4].split(" (")[0], c[5])
    table = {}
    for l in rep.splitlines():
        c = [x.strip() for x in l.strip("|").split("|")]
        if re.match(r"F\d\d$", c[0]) and len(c) == 7: table[c[0]] = (c[4], c[5], c[6])
    assert len(status) == 50 and table == status
    assert "1569 passed" in rep and "make eval" in rep and "make demo" in rep and "II_REQUIRE_DB=1 II_REQUIRE_BROWSER=1 make test" in rep
