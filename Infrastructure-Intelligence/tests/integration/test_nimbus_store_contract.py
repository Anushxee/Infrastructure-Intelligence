"""Static regression contracts for the Nimbus Store deployment fixes."""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "apps/nimbus-store/docker-compose.yml"
GATEWAY = ROOT / "apps/nimbus-store/services/api-gateway/src/index.js"


def test_nimbus_containers_have_unique_names():
    source = COMPOSE.read_text()
    expected = {
        "postgres": "nimbus-store-postgres",
        "product-service": "nimbus-store-product-service",
        "order-service": "nimbus-store-order-service",
        "api-gateway": "nimbus-store-api-gateway",
        "frontend": "nimbus-store-frontend",
    }
    for name in expected.values():
        assert f"container_name: {name}" in source
    assert len(set(expected.values())) == len(expected)


def test_nimbus_database_alias_and_service_hosts_are_explicit():
    source = COMPOSE.read_text()
    assert re.search(r"aliases:\s*\n\s+- nimbus-db", source)
    assert source.count("PGHOST: nimbus-db") == 2
    assert "PGHOST: postgres" not in source


def test_gateway_proxies_are_registered_before_json_body_parser():
    source = GATEWAY.read_text()
    products_proxy = source.index("'/api/products'")
    orders_proxy = source.index("'/api/orders'")
    json_parser = source.index("app.use(express.json())")
    assert products_proxy < json_parser
    assert orders_proxy < json_parser


def test_gateway_has_liveness_and_dependency_health_routes():
    source = GATEWAY.read_text()
    assert "app.get('/health'" in source
    assert "app.get('/health/deep'" in source
