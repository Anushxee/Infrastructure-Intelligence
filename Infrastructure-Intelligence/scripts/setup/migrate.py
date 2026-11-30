#!/usr/bin/env python3
"""Apply database migrations.   python3 scripts/setup/migrate.py [--reset --yes]   (DATABASE_URL env, default local dev DB)"""
import argparse, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "services" / "incident-platform"))
from ii_platform.db import apply_migrations, connect, database_url, reset_database

ap = argparse.ArgumentParser(); ap.add_argument("--reset", action="store_true", help="DROP ALL DATA first"); ap.add_argument("--yes", action="store_true")
a = ap.parse_args()
with connect() as conn:
    if a.reset:
        if not a.yes:
            sys.exit("refusing to reset without --yes")
        reset_database(conn, confirm=True); print("database reset")
    print("applied:", apply_migrations(conn) or "nothing (up to date)", "->", database_url().rsplit("@", 1)[-1])
