from __future__ import annotations
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def scenarios_dir() -> Path:
    return Path(os.environ.get("II_SCENARIOS_DIR") or ROOT / "scenarios")
