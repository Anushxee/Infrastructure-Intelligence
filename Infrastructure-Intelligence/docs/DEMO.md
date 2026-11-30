# Demo guide

Two ways to see the platform work. Both use the real detector, correlator, RCA, impact and priority engines and the real database. Faults are **simulated** by the scenario signal model; the output says so.

* **Automated (about 10 seconds to run, 2 minutes to read the output; nothing to click):** `make demo`
* **Guided (15 minutes, in the browser):** follow [the walkthrough](#guided-walkthrough-in-the-browser)

Prerequisites: [SETUP.md](SETUP.md) (Python packages and a running PostgreSQL).

---

## 1. Automated demo

```bash
make demo                    # = python3 scripts/demo/demo.py
```

It creates a private throw-away database and API server on a free port, generates random tokens, runs a scenario end to end, prints what it finds, and drops everything at the end. It exits non-zero if any of its 25 checks fails, and writes `build/demo-report.json`.

Options:

| Option | Use |
|---|---|
| `--scenario <id>` / `--pick N` | choose another scenario from the 50 (ids are listed in the UI and at `GET /api/scenarios`) |
| `--pause` | wait for Enter between steps - for presenting |
| `--serve` (`make demo-serve`) | after the checks, keep the server up and print URL + tokens so you can open the UI on the very incident the demo created |
| `--url ... --admin-token ... --responder-token ... --viewer-token ...` | drive an already running server instead |

### What each step shows (and what to say)

| # | Step | What to point at |
|---|---|---|
| 1 | Platform up, identity | Every call is authenticated; an unknown token gets 401. |
| 2 | Overview before | Zero incidents; the dependency graph (13 services, 8 of them simulated) is loaded and labelled as design-time. |
| 3 | Pick a scenario | 50 scenarios. The *expected chain* is **judging data**, never fed to the engines. A viewer cannot start a run (403). |
| 4 | Start the run | Admin starts it; telemetry flows through the real pipeline; an incident appears in ~2 s. Mode is `simulated`. |
| 5 | The incident | Priority and its source, a response deadline, affected services. |
| 6 | Root cause | Ranked hypotheses, each with evidence references; evidence counted by provenance (observed vs simulated); the weights are documented as *tuned, not validated*. |
| 7 | Impact | **Observed** and **predicted** impact are separate lists; every observed item cites evidence; "why this priority" lists each contributing factor. |
| 8 | Investigator | Rule-based, grounded in stored evidence, lists missing evidence, `executes_anything: false`. No LLM, no key. |
| 9 | Respond | A viewer cannot change status (403); a responder walks ACKNOWLEDGED → TRIAGED → INVESTIGATING → MITIGATING; skipping to RESOLVED is refused (409). |
| 10 | Recover | Recovery moves the incident to RECOVERY_VERIFY, **not** RESOLVED; verified evidence unlocks RESOLVED; then the *responder* resolves it. |
| 11 | Replay | The incident is rebuilt from its durable event log: gapless, and the final state equals the live state. |
| 12 | Postmortem, handoff | Facts only; the root cause is labelled "not independently confirmed" unless established; the handoff shows nothing active. |
| 13 | Audit, overview | Every change has an actor; the overview now counts one closed incident. |

---

## 2. Guided walkthrough in the browser

### Start
```bash
make ui                                   # API + UI on :8000; dev tokens are throw-away
```
In a second terminal, create one live incident through the real pipeline (its response countdown is live, so it will show as overdue after the target passes):
```bash
python3 scripts/demo/seed_incident_room.py --service-token svc-dev-token-0000000 --responder-token resp-dev-token-000000
```
Open **http://127.0.0.1:8000/ui**. Open **Settings** and paste a token (these are the `make ui` dev tokens, **local use only**):

| Role | Token |
|---|---|
| viewer | `viewer-dev-token-000000` |
| responder | `resp-dev-token-000000` |
| admin | `admin-dev-token-00000` |

Use the theme button in the header ("Toggle light and dark theme") to switch between the light theme and the charcoal dark theme; it remembers your choice.

### Tour
1. **Overview** (`#/dashboard`). The tiles: active incidents, HIGH / MEDIUM / LOW, *Response overdue* (turns red when an incident is past its deadline with nobody responding). Below: status counts, service heat, recent incidents. Click a recent incident.
2. **Incident Room.** Top: title, status, **priority** (colour and text, never colour alone) and the **countdown to the response deadline**, which turns into an obvious `OVERDUE +mm:ss` state. Then, as the page continues:
   * **Dependency graph**: red outline = *affected* (anomalous), thick blue outline = the suspect, nodes labelled "no anomaly" = *correlated* (on the dependency path but not symptomatic), a dashed red line = a broken dependency. Services not drawn are *unaffected*; the **Topology** page shows all of them side by side.
   * **Root cause**: the suspect, a confidence figure, ranked hypotheses; open a hypothesis to read its reasons and evidence. A **Missing evidence** section states what is not known - uncertainty is never hidden.
   * **Impact**: *observed* (measured, cites evidence) and *predicted* (a forecast) in separate sections.
   * **Evidence**: each item has provenance (`observed` / `simulated`) and an expandable raw payload.
   * **Timeline, tasks, comments, audit** and **Runbook / actions** (a responder can request an allow-listed action; risky ones need a different admin to approve; default `dry_run` only records the command).
   * **Ask the investigator**: choose a question; the answer cites the facts it used and lists what is missing.
3. As a **responder**, change the status step by step. Try jumping to RESOLVED: the server refuses, the UI shows why.
4. **Replay** (link in the room header): step through the incident frame by frame; the panel states whether the replayed state equals the live state.
5. **Postmortem**: facts, timing, root cause with its confidence state, recommendations; open **Markdown export** to copy it.
6. **Topology** (`#/topology`): the dependency graph. Dashed outline = simulated service; red = symptomatic; the primary suspect has a heavier ring; the table below lists the same data and works without sight of the graph. The note says plainly that the graph is the design-time catalog, not live health.
7. **Scenarios** (`#/scenarios`): filter by category or search; open one to read its contract and signal chain. As **admin**, enter a reason and **Start run**; you land on the run page.
8. **Scenario run**: steps INJECTING → ACTIVE → COMPLETED. When ACTIVE, **Recover**. The verdict and its individual checks appear; follow the link to the incident it created.
9. **Evaluation** (`#/evaluation`): measured latency, RCA and priority accuracy with denominators; unmeasured numbers show as unmeasured, not zero.
10. **Handoff**: what the next shift must pick up.
11. Resize the window to phone width: every page reflows with no sideways scrolling and the navigation scrolls horizontally.

### Role contrast (2 minutes)
Switch the token to **viewer** and try to change a status, start a run or approve an action: buttons are disabled and, if you call the API directly, the server returns 403. This is the point: the UI never *grants* anything.

---

## 3. Same thing from the command line

```bash
API=http://127.0.0.1:8000; V="Authorization: Bearer viewer-dev-token-000000"; A="Authorization: Bearer admin-dev-token-00000"; J='Content-Type: application/json'

curl -s $API/health
curl -s $API/api/dashboard -H "$V" | python3 -m json.tool | head -30
# start a run (admin), watch it, recover it
RID=$(curl -s -X POST $API/api/scenarios/F01/runs -H "$A" -H "$J" -H "Idempotency-Key: cli-demo-run-0001" -d '{"parameters":{},"reason":"cli demo"}' | python3 -c "import sys,json;print(json.load(sys.stdin)['run']['run_id'])")
sleep 3; curl -s $API/api/scenario-runs/$RID -H "$V" | python3 -m json.tool | head -20
IID=$(curl -s $API/api/scenario-runs/$RID -H "$V" | python3 -c "import sys,json;print(json.load(sys.stdin)['run']['incident_id'])")
curl -s $API/api/incidents/$IID/hypotheses -H "$V" | python3 -m json.tool | head -30
curl -s $API/api/incidents/$IID/impact -H "$V" | python3 -m json.tool | head -30
curl -s -X POST $API/api/scenario-runs/$RID/recover -H "$A" -H "Idempotency-Key: cli-demo-recover-0001" >/dev/null
curl -s $API/api/incidents/$IID/replay -H "$V" | python3 -c "import sys,json;r=json.load(sys.stdin);print(r['frame_count'],'frames; gapless',r['gapless'],'; matches live',r['consistent_with_live'])"
```
(`F01` is a scenario id; list them with `curl -s $API/api/scenarios -H "$V"`.) The full endpoint list is in [API.md](API.md); interactive docs are at `$API/docs`.

---

## 4. Honest limits to state during a demo

* Faults are **simulated**; no container is broken. The result of each run says `simulated`.
* The RCA weights were tuned on the same 50 scenarios used to evaluate them (38 PASS / 12 PARTIAL / 0 FAIL; top-1 root cause 37/50; priority matched 23/50 with every miss an over-call). These are in-sample figures.
* Time inside a scenario is simulated time; deadlines shown for a scenario incident are measured on that simulated clock.
* `live` action execution and Docker-Compose-based PostgreSQL were not verified on a clean machine.
* Bearer-token authentication is for a controlled lab, not production.

## 5. Re-recording / resetting
`make demo` leaves nothing behind. For the UI demo database: `python3 scripts/setup/migrate.py --reset --yes` (destroys all data in `DATABASE_URL`).
