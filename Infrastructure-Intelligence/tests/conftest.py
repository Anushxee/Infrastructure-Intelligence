"""Shared fixtures. Postgres tests use a throw-away database created from the real migrations.
Set II_REQUIRE_DB=1 (CI) to FAIL instead of skip when Postgres is unreachable."""
import os, uuid
from contextlib import contextmanager
import pytest

ADMIN_URL = os.environ.get("II_TEST_PG_ADMIN_URL", "postgresql://ii:ii@localhost:5432/postgres")


def _swap_db(url: str, name: str) -> str:
    return url.rsplit("/", 1)[0] + "/" + name


@contextmanager
def temp_database(migrate=True):
    import psycopg
    from ii_platform.db import apply_migrations, connect
    name = f"ii_test_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    url = _swap_db(ADMIN_URL, name)
    try:
        if migrate:
            with connect(url) as c:
                apply_migrations(c)
        yield url
    finally:
        with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(scope="session")
def pg_url():
    try:
        with temp_database() as url:
            yield url
    except Exception as e:                                   # noqa: BLE001
        if os.environ.get("II_REQUIRE_DB") == "1":
            raise
        pytest.skip(f"PostgreSQL unavailable ({type(e).__name__}); set II_REQUIRE_DB=1 to make this a failure")


@pytest.fixture
def db(pg_url):
    """Autocommit connection on a migrated DB, all tables emptied before each test."""
    from ii_platform.db import connect
    conn = connect(pg_url)
    tables = [r["tablename"] for r in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname='public' AND tablename NOT IN ('schema_migrations','status_transitions','action_transitions','scenario_run_transitions')").fetchall()]
    conn.execute("TRUNCATE " + ", ".join(tables) + " RESTART IDENTITY CASCADE")
    yield conn
    conn.close()
