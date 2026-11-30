"""Filesystem snapshot repository (read/write of canonical snapshots). Idempotent and atomic."""
from __future__ import annotations
import json
from pathlib import Path

from .models import TopologySnapshot


class FileSnapshotStore:
    def __init__(self, directory):
        self.dir = Path(directory); self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, snap_id: str, captured_at: str) -> Path:
        return self.dir / f"snapshot_{captured_at.replace(':', '').replace('-', '')}_{snap_id[:8]}.json"

    def save(self, snap: TopologySnapshot) -> Path:
        p = self._path(snap.snapshot_id, snap.captured_at)
        if p.exists():                       # same observation saved twice -> same file, no duplicate
            return p
        tmp = p.with_suffix(".tmp"); tmp.write_text(json.dumps(snap.to_dict(), indent=2), encoding="utf-8"); tmp.replace(p)
        return p

    def _all(self) -> list[dict]:
        return sorted((json.loads(p.read_text(encoding="utf-8")) for p in self.dir.glob("snapshot_*.json")),
                      key=lambda d: (d["captured_at"], d["snapshot_id"]))

    def list_ids(self) -> list[str]:
        return [d["snapshot_id"] for d in self._all()]

    def get(self, snapshot_id: str) -> dict | None:
        return next((d for d in self._all() if d["snapshot_id"] == snapshot_id), None)

    def latest(self) -> dict | None:
        a = self._all(); return a[-1] if a else None
