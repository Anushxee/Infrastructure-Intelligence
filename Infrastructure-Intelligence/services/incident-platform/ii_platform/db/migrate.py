"""Forward-only SQL migrations with checksums. Applied versions are immutable: editing an applied file is an error."""
from __future__ import annotations
import hashlib, re
from pathlib import Path

LOCK_ID = 7_340_001            # pg advisory lock: concurrent migrators serialise instead of racing


class MigrationError(RuntimeError):
    pass


def migrations_dir() -> Path:
    return Path(__file__).resolve().parents[4] / "database" / "migrations"


def _discover(directory: Path) -> list[tuple[str, Path, str]]:
    out = []
    for p in sorted(directory.glob("*.sql")):
        if not re.match(r"^\d{4}_[a-z0-9_]+\.sql$", p.name):
            raise MigrationError(f"bad migration filename {p.name!r} (expected 0001_name.sql)")
        out.append((p.name[:4], p, hashlib.sha256(p.read_bytes()).hexdigest()))
    versions = [v for v, _, _ in out]
    if len(set(versions)) != len(versions):
        raise MigrationError("duplicate migration version numbers")
    return out


def applied_versions(conn) -> dict[str, str]:
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, name TEXT NOT NULL, checksum TEXT NOT NULL, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())")
    conn.commit()
    return {r["version"]: r["checksum"] for r in conn.execute("SELECT version, checksum FROM schema_migrations").fetchall()}


def apply_migrations(conn, directory: Path | None = None) -> list[str]:
    """Apply pending migrations in order, each in its own transaction. Returns versions applied now."""
    directory = directory or migrations_dir()
    conn.execute("SELECT pg_advisory_lock(%s)", (LOCK_ID,))
    try:
        done, newly = applied_versions(conn), []
        for version, path, checksum in _discover(directory):
            if version in done:
                if done[version] != checksum:
                    raise MigrationError(f"migration {path.name} was modified after being applied (checksum mismatch)")
                continue
            with conn.transaction():
                conn.execute(path.read_text(encoding="utf-8"))
                conn.execute("INSERT INTO schema_migrations(version, name, checksum) VALUES (%s,%s,%s)", (version, path.name, checksum))
            newly.append(version)
        conn.commit()
        return newly
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s)", (LOCK_ID,)); conn.commit()


def reset_database(conn, *, confirm: bool = False) -> None:
    """DESTRUCTIVE: drops everything in schema public. Requires confirm=True."""
    if not confirm:
        raise MigrationError("reset_database requires confirm=True")
    conn.execute("DROP SCHEMA public CASCADE"); conn.execute("CREATE SCHEMA public"); conn.commit()
