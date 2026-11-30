"""Overview data for the Dashboard and Topology views (Stage 23). Read-only, derived only from stored rows and the shared catalog; the browser computes nothing but layout.
/api/topology is the CATALOG topology (design-time dependency graph the intelligence engine reasons over), not live discovery: the Nimbus Infrastructure page shows live discovery."""
from __future__ import annotations

from collections import Counter

from fastapi import APIRouter, Depends, Request

from ii_scenarios.world import World
from ii_shared import contracts
from ..incident.postmortem import TERMINAL
from . import schemas as S
from .auth import Principal
from .routes import _now, get_conn, incident_out, perm

router = APIRouter()
PRIORITIES = ("HIGH", "MEDIUM", "LOW")


def _catalog() -> dict:
    import json
    return json.loads((contracts.shared_dir() / "constants" / "service_catalog.json").read_text(encoding="utf-8"))


@router.get("/api/topology", tags=["overview"], summary="Catalog dependency graph (source depends on target) with service kinds, criticality and customer-facing capabilities")
def topology(p: Principal = Depends(perm("incident:read"))):
    w, cat = World(), _catalog()
    services = [{"id": sid, "kind": s["kind"], "simulated": bool(s.get("simulated")), "criticality": (cat["services"].get(sid) or {}).get("criticality", "low")} for sid, s in sorted(w.services.items())]
    edges = [{"edge_id": f"{s}->{t}:{port}", "source": s, "target": t, "port": port} for s, t, port in w.edges]
    caps = [{"name": n, "customer_facing": c["customer_facing"], "criticality": c["criticality"], "path": c["path"]} for n, c in cat["capabilities"].items()]
    return {"services": services, "edges": edges, "capabilities": caps, "source": "catalog",
            "note": "Design-time dependency graph used by correlation, RCA and impact. 'simulated' services have no real container in the local Nimbus Store; live discovery is on the Nimbus Infrastructure page."}


@router.get("/api/dashboard", tags=["overview"], summary="Operational summary: active incidents by priority/status, overdue, per-service incident heat, recent incidents, scenario activity")
def dashboard(request: Request, p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    now = request.app.state.clock()
    rows = conn.execute("SELECT * FROM incidents ORDER BY created_at DESC, id").fetchall()
    active = [r for r in rows if r["status"] not in TERMINAL]
    by_pri = Counter(r["priority"] for r in active)
    by_status = Counter(r["status"] for r in active)
    overdue = [r for r in active if r["response_deadline"] is not None and r["response_deadline"] < now and r["status"] in ("DETECTED", "ACKNOWLEDGED", "TRIAGED", "REOPENED")]
    heat: dict[str, list] = {}
    suspects: Counter = Counter()
    for r in active:
        for s in set(r["affected_services"]) | ({r["primary_suspect"]} if r["primary_suspect"] else set()):
            heat.setdefault(s, []).append(str(r["id"]))
        if r["primary_suspect"]: suspects[r["primary_suspect"]] += 1
    runs = Counter(x["status"] for x in conn.execute("SELECT status FROM scenario_runs").fetchall())
    ev = conn.execute("SELECT count(DISTINCT r.scenario_id) n FROM evaluations e JOIN scenario_runs r ON r.id = e.scenario_run_id").fetchone()["n"]
    return {"server_time": S.iso(now),
            "incidents": {"total": len(rows), "active": len(active), "closed": len(rows) - len(active), "by_priority": {k: by_pri.get(k, 0) for k in PRIORITIES}, "by_status": dict(sorted(by_status.items())),
                          "overdue_response": len(overdue), "overdue_ids": [str(r["id"]) for r in overdue][:20],
                          "note": "overdue_response = still before MITIGATING and past its response deadline (a TARGET, not a repair time)"},
            "service_heat": [{"service_id": s, "active_incidents": len(ids), "suspect_incidents": suspects.get(s, 0), "incident_ids": ids[:10]} for s, ids in sorted(heat.items(), key=lambda kv: (-len(kv[1]), kv[0]))],
            "recent": [incident_out(r) for r in rows[:8]],
            "scenarios": {"runs_by_status": dict(sorted(runs.items())), "evaluated_scenarios": ev}}
