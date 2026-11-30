#!/usr/bin/env bash
# Start/stop the three local Compose projects in dependency-safe order.
set -Eeuo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_FILE="$ROOT/.env"
ACTION="${1:-}"

usage() {
  cat <<'USAGE'
Usage: scripts/demo/stack.sh {up|down|status}

up      Build/start Incident Platform, then Nimbus Store, then TaskFlow.
down    Stop TaskFlow, then Nimbus Store, then Incident Platform (keeps volumes).
status  Show the state of all three Compose projects.

Requires Docker Desktop/Engine and a project-root .env file.
USAGE
}

if [[ ! -f "$ENV_FILE" ]]; then
  echo "Missing $ENV_FILE. Create it first with: cp .env.example .env" >&2
  exit 2
fi
if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo "Docker CLI/daemon is unavailable. Start Docker Desktop and enable WSL integration." >&2
  exit 2
fi

compose_platform() {
  docker compose --env-file "$ENV_FILE" -f "$ROOT/docker-compose.yml" -p ii-platform "$@"
}
compose_nimbus() {
  docker compose --env-file "$ENV_FILE" -f "$ROOT/apps/nimbus-store/docker-compose.yml" -p nimbus-store "$@"
}
compose_taskflow() {
  docker compose --env-file "$ENV_FILE" -f "$ROOT/apps/taskflow-reference/docker-compose.yml" -p taskflow-reference "$@"
}

case "$ACTION" in
  up)
    echo "[1/3] Starting Incident Platform, PostgreSQL, Redis and creating ii-platform network..."
    compose_platform up -d --build
    echo "[2/3] Starting Nimbus Store..."
    compose_nimbus up -d --build
    echo "[3/3] Starting TaskFlow..."
    compose_taskflow up -d --build
    echo "\nAll Compose projects have been asked to start. Check readiness with: make stack-status"
    ;;
  down)
    echo "Stopping TaskFlow..."
    compose_taskflow down
    echo "Stopping Nimbus Store..."
    compose_nimbus down
    echo "Stopping Incident Platform (named volumes are preserved)..."
    compose_platform down
    ;;
  status)
    echo "=== Incident Platform ==="
    compose_platform ps
    echo "=== Nimbus Store ==="
    compose_nimbus ps
    echo "=== TaskFlow ==="
    compose_taskflow ps
    ;;
  *) usage; exit 2 ;;
esac
