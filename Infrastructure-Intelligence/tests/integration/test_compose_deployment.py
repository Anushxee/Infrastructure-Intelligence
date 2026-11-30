from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parents[2]


def load_compose(path: str) -> dict:
    data = yaml.safe_load((ROOT / path).read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    assert isinstance(data.get("services"), dict)
    return data


def test_platform_compose_defines_database_redis_api_and_shared_network():
    compose = load_compose("docker-compose.yml")
    assert set(compose["services"]) == {"postgres", "redis", "api", "otel-bridge", "discovery-agent"}
    discovery = compose["services"]["discovery-agent"]
    assert discovery["profiles"] == ["discovery"]
    assert discovery["pid"] == "host"
    assert "./agents/discovery-agent/agent/output:/app/output" in discovery["volumes"]
    assert compose["networks"]["ii-platform"]["name"] == "ii-platform"
    assert compose["services"]["api"]["depends_on"]["postgres"]["condition"] == "service_healthy"
    assert compose["services"]["api"]["depends_on"]["redis"]["condition"] == "service_healthy"
    assert "ii-platform-postgres" in compose["volumes"]
    assert "ii-platform-redis" in compose["volumes"]


def test_platform_api_migrates_before_start_and_has_database_healthcheck():
    compose = load_compose("docker-compose.yml")
    api = compose["services"]["api"]
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "scripts/setup/migrate.py" in dockerfile
    assert "uvicorn --factory ii_platform.api.app:create_app" in dockerfile
    assert api["healthcheck"]["test"]
    assert api["environment"]["II_API_TOKENS"].startswith("${II_API_TOKENS:")
    assert api["environment"]["II_ACTIONS_MODE"] == "${II_ACTIONS_MODE:-dry_run}"


def test_platform_host_ports_bind_to_loopback_by_default():
    compose = load_compose("docker-compose.yml")
    for service, expected_port in (("api", "18000"), ("postgres", "15434"), ("redis", "16380")):
        published = compose["services"][service]["ports"][0]
        assert "127.0.0.1" in published
        assert expected_port in published


def test_both_application_compose_projects_use_the_platform_external_network():
    for path in ("apps/nimbus-store/docker-compose.yml", "apps/taskflow-reference/docker-compose.yml"):
        compose = load_compose(path)
        network = compose["networks"]["ii-platform"]
        assert network["external"] is True


def test_fault_injection_remains_disabled_by_default_in_both_demo_stacks():
    for path in ("apps/nimbus-store/docker-compose.yml", "apps/taskflow-reference/docker-compose.yml"):
        compose = load_compose(path)
        fault_services = [s for s in compose["services"].values() if s.get("labels", {}).get("ii.fault-injection.enabled") == "true"]
        assert len(fault_services) >= 3
        for service in fault_services:
            assert service["environment"]["II_HTTP_FAULTS_ENABLED"] == "${II_HTTP_FAULTS_ENABLED:-0}"


def test_stack_script_starts_platform_before_apps_and_stops_in_reverse_order():
    script = (ROOT / "scripts/demo/stack.sh").read_text(encoding="utf-8")
    up = script.split('  up)', 1)[1].split('  down)', 1)[0]
    down = script.split('  down)', 1)[1].split('  status)', 1)[0]
    assert up.index("compose_platform up") < up.index("compose_nimbus up") < up.index("compose_taskflow up")
    assert down.index("compose_taskflow down") < down.index("compose_nimbus down") < down.index("compose_platform down")
    assert "docker info" in script
    assert "Missing $ENV_FILE" in script


def test_dockerfile_keeps_repository_relative_runtime_assets():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    for required in ("shared/python", "services/incident-platform", "services/intelligence-engine", "database/migrations", "scenarios", "frontend/incident-room"):
        assert required in dockerfile or required in (ROOT / ".dockerignore").read_text(encoding="utf-8")
    assert "USER 10001:10001" in dockerfile


def test_env_example_documents_non_conflicting_loopback_ports():
    env = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "II_API_PORT=18000" in env
    assert "II_POSTGRES_PORT=15434" in env
    assert "II_REDIS_PORT=16380" in env
    assert "II_BIND_ADDRESS=127.0.0.1" in env


def test_otel_bridge_is_internal_and_waits_for_healthy_api():
    compose = load_compose("docker-compose.yml")
    bridge = compose["services"]["otel-bridge"]
    assert bridge["depends_on"]["api"]["condition"] == "service_healthy"
    assert bridge["environment"]["II_OTEL_API_URL"] == "http://api:8000/v1/metrics"
    assert "ii-platform" in bridge["networks"]
    assert bridge["environment"]["II_OTEL_TOKEN"].startswith("${II_OTEL_TOKEN:")
