import os
import psycopg
from psycopg.rows import dict_row

DEFAULT_URL = "postgresql://ii:ii@localhost:5432/ii_dev"


def database_url() -> str:
    return os.environ.get("DATABASE_URL", DEFAULT_URL)


def connect(url: str | None = None, autocommit: bool = True, **kw) -> psycopg.Connection:
    """Sync connection returning dict rows. Autocommit by default so `with conn.transaction()` is a REAL transaction (never a savepoint)."""
    return psycopg.connect(url or database_url(), row_factory=dict_row, autocommit=autocommit, **kw)
