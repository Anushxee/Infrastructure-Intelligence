#!/bin/bash
cd "$(dirname "$0")/../.."
export DATABASE_URL=postgresql://ii:ii@localhost:5432/ii_dev PYTHONPATH=shared/python:services/incident-platform:services/intelligence-engine
export II_API_TOKENS='{"live-service-token-0001":{"actor":"intelligence-engine","role":"service"},"live-alice-token-000001":{"actor":"alice","role":"responder"},"live-viewer-token-00001":{"actor":"vera","role":"viewer"}}'
python3 scripts/setup/migrate.py >/dev/null
PGPASSWORD=ii psql -h localhost -U ii -d ii_dev -qAt -c "TRUNCATE incidents, raw_events, anomalies, idempotency_keys, audit_log RESTART IDENTITY CASCADE" >/dev/null
setsid python3 -m uvicorn --factory ii_platform.api.app:create_app --port 8765 --log-level warning >/tmp/uv.log 2>&1 &
echo $! > /tmp/uv.pid
trap 'kill $(cat /tmp/uv.pid) 2>/dev/null' EXIT
for i in $(seq 1 40); do curl -sf -m 2 localhost:8765/health >/dev/null && break; sleep .3; done
C="curl -s -m 10"; SV="Authorization: Bearer live-service-token-0001"; AL="Authorization: Bearer live-alice-token-000001"; VW="Authorization: Bearer live-viewer-token-00001"; J='Content-Type: application/json'
G=shared/contracts/examples/golden/anomaly_detected.golden.json
echo "1) health:"; $C localhost:8765/health; echo
echo "2) no token ->"; $C -o /dev/null -w "HTTP %{http_code}\n" localhost:8765/api/incidents
echo "3) GATE A over real HTTP:"; R=$($C -X POST localhost:8765/api/events -H "$SV" -H "$J" -d @$G); echo "$R"
IID=$(echo "$R" | python3 -c "import sys,json;print(json.load(sys.stdin)['incident_id'])")
echo "4) redelivery:"; $C -X POST localhost:8765/api/events -H "$SV" -H "$J" -d @$G | cut -c1-110; echo
echo "5) viewer reads incident:"; $C localhost:8765/api/incidents/$IID -H "$VW" | python3 -c "import sys,json;i=json.load(sys.stdin)['incident'];print({k:i[k] for k in ('status','priority','priority_source','response_target_minutes','version','last_sequence','affected_services')})"
echo "6) viewer tries PATCH status:"; $C -X PATCH localhost:8765/api/incidents/$IID/status -H "$VW" -H "$J" -d '{"status":"ACKNOWLEDGED"}' -w ' HTTP %{http_code}\n'
echo "7) alice skips to RESOLVED:"; $C -X PATCH localhost:8765/api/incidents/$IID/status -H "$AL" -H "$J" -d '{"status":"RESOLVED"}' -w ' HTTP %{http_code}\n'
echo "8) alice acknowledges (expected_version=1):"; $C -X PATCH localhost:8765/api/incidents/$IID/status -H "$AL" -H "$J" -d '{"status":"ACKNOWLEDGED","expected_version":1}' | python3 -c "import sys,json;b=json.load(sys.stdin);print(b['incident']['status'],'v',b['incident']['version'],[(e['sequence'],e['event_type']) for e in b['events']])"
echo "9) catch-up after_sequence=2:"; $C "localhost:8765/api/incidents/$IID/timeline?after_sequence=2" -H "$VW" | python3 -c "import sys,json;b=json.load(sys.stdin);print([(e['sequence'],e['event_type'],e['actor']) for e in b['events']],'last_sequence',b['last_sequence'])"
echo "10) audit rows:"; PGPASSWORD=ii psql -h localhost -U ii -d ii_dev -qAt -c "select action||' / '||result||' / '||actor from audit_log order by created_at"
echo "server log:"; cat /tmp/uv.log | tail -3
