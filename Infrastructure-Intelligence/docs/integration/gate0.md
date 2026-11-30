# GATE 0 - MVP baseline record

Tag: `v0.1-mvp-baseline`  |  Automated test: `tests/end_to_end/test_gate0_baseline.py`

Evidence classes (kept distinct on purpose):
* **REPLAY** - reproduced by the automated test from recorded artifacts, no Docker.
* **OWNER-ATTESTED** - verified manually by the project owner on their Docker Desktop
  machine and reported to the engineer. NOT independently reproduced in the
  engineer's (Docker-less) environment. Accepted as PASS by explicit owner instruction.

| Item | Status | Evidence class |
|---|---|---|
| Recorded healthy/failure pair classified from snapshot contents (192430: 5 nodes/2 edges; 192653: 3 nodes/0 edges) | PASS | REPLAY |
| compare_snapshots.py output == recorded topology_change_event.json (`changes`) | PASS | REPLAY |
| correlation.py(healthy snapshot, event) == recorded correlation_graph.json (exact) | PASS | REPLAY |
| Infrastructure API `/api/correlation` serves graph; 404 `no_data` when absent; page returns 200 | PASS | REPLAY |
| Nimbus Store starts healthy in Docker | PASS | OWNER-ATTESTED |
| Live discovery agent run (docker ps / inspect / exec) | PASS | OWNER-ATTESTED |
| Failure caused by a controlled injection | PASS | OWNER-ATTESTED |
| Recovery after the failure | PASS | OWNER-ATTESTED |
| Browser rendering of the Infrastructure page | PASS | OWNER-ATTESTED |

## Facts about the recorded evidence
* 23 recorded snapshots (4 in `output/`, 19 in `agent/output/`; see PROVENANCE.json).
* Snapshots dated 2026-09-05 predate the TCP-sampling fix and contain **inverted edges with
  ephemeral ports**; they are legacy-format evidence only.
* 13 of 23 snapshots have all nodes but zero edges (idle sampling). See Finding F-3.

## Findings carried into post-baseline work
| ID | Finding | Resolution |
|---|---|---|
| F-1 | `correlation.py` yields empty relationships if given the failure snapshot | Repaired: relationships now also derive from the event's added/removed edges (order-independent). |
| F-2 | Legacy 09-05 snapshots have inverted/ephemeral-port edges | Normalizer rejects them with a warning (`EPHEMERAL_REMOTE_PORT`). |
| F-3 | Edge discovery is sampling dependent: 0 edges can be a *healthy idle* snapshot | Repaired: `TopologyGraph` edge lifecycle (ACTIVE / UNOBSERVED / BROKEN / EXPIRED). Absence of an edge is only "removal" evidence if an endpoint disappeared. |
| F-4 | No stable `edge_id`, `schema_version`, `captured_at`; edges keyed by container id | Repaired: canonical normalizer (Stage 1). |
| F-5 | Windows paths in the change event; CRLF; pycache/backups/junk dirs in tree | Repaired: POSIX paths; `.gitattributes`; hygiene at import. |
