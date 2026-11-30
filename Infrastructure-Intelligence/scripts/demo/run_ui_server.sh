#!/bin/bash
# Local demo server: migrate a dev DB, start the API (which also serves /ui) on :8000. Tokens are throw-away dev tokens - never commit real ones.
# Usage: scripts/demo/run_ui_server.sh   (then: python3 scripts/demo/seed_incident_room.py --service-token svc-dev-token-0000000 --responder-token resp-dev-token-000000)
set -euo pipefail
cd "$(dirname "$0")/../.."
if [ -f .env ]; then
  set -a
  source .env
  set +a
fi
export DATABASE_URL="${DATABASE_URL:-postgresql://${POSTGRES_USER:-ii}:${POSTGRES_PASSWORD:-ii}@127.0.0.1:${II_POSTGRES_PORT:-5432}/${POSTGRES_DB:-ii_dev}}"
if [ -z "${II_API_TOKENS:-}" ]; then   # (a ${VAR:-{json}} default would be cut at the first closing brace, hence the explicit test)
  II_API_TOKENS='{"viewer-dev-token-000000":{"actor":"vera","role":"viewer"},"resp-dev-token-000000":{"actor":"riya","role":"responder"},"admin-dev-token-00000":{"actor":"ada","role":"admin"},"svc-dev-token-0000000":{"actor":"intelligence-engine","role":"service"}}'
fi
export II_API_TOKENS
export PYTHONPATH="shared/python:services/intelligence-engine:services/incident-platform"
python3 scripts/setup/migrate.py
exec python3 -m uvicorn --factory ii_platform.api.app:create_app --host 127.0.0.1 --port "${PORT:-8000}"
