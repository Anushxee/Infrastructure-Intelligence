#!/usr/bin/env python3
"""Create a deterministic category-stratified evaluation split manifest.

This tool does not make an already-seen dataset independent. The manifest records
that limitation and is intended to govern genuinely new/prospective scenarios.
"""
from __future__ import annotations
import argparse
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))
from spec_names import SPEC_FLAT  # noqa: E402


def make_split(ids: list[str], *, seed: str, holdout_fraction: float = 0.2) -> dict:
    if not 0.1 <= holdout_fraction <= 0.4:
        raise ValueError("holdout_fraction must be between 0.1 and 0.4")
    unknown = sorted(set(ids) - set(SPEC_FLAT))
    if unknown:
        raise ValueError(f"unknown scenario ids: {', '.join(unknown)}")
    if len(set(ids)) != len(ids):
        raise ValueError("scenario IDs must be unique")
    by_category: dict[str, list[str]] = {}
    for sid in ids:
        _name, category = SPEC_FLAT[sid]
        by_category.setdefault(category, []).append(sid)
    train, holdout = [], []
    for category, members in sorted(by_category.items()):
        ranked = sorted(members, key=lambda sid: hashlib.sha256(f"{seed}:{category}:{sid}".encode()).hexdigest())
        count = max(1, round(len(ranked) * holdout_fraction)) if len(ranked) >= 2 else 0
        holdout.extend(ranked[:count])
        train.extend(ranked[count:])
    train, holdout = sorted(train), sorted(holdout)
    if set(train) & set(holdout) or set(train) | set(holdout) != set(ids):
        raise AssertionError("split partition invariant failed")
    return {
        "schema_version": 1,
        "seed": seed,
        "holdout_fraction_requested": holdout_fraction,
        "train_ids": train,
        "holdout_ids": holdout,
        "categories": {category: {"train": sorted(s for s in train if SPEC_FLAT[s][1] == category),
                                   "holdout": sorted(s for s in holdout if SPEC_FLAT[s][1] == category)}
                       for category in sorted(by_category)},
        "independence": {
            "status": "PROSPECTIVE_ONLY",
            "warning": "A split generated after scenarios or their outcomes were used for tuning is retrospective, not an independent holdout. Freeze detector/RCA/impact configuration before running holdout scenarios; never use holdout outcomes to tune.",
            "configuration_must_be_frozen_before_holdout": True,
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ids", default=",".join(sorted(SPEC_FLAT)), help="comma-separated scenario IDs")
    ap.add_argument("--seed", default="ii-prospective-v1")
    ap.add_argument("--holdout-fraction", type=float, default=0.2)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    result = make_split([x.strip() for x in args.ids.split(",") if x.strip()],
                        seed=args.seed, holdout_fraction=args.holdout_fraction)
    path = Path(args.out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(f"train={len(result['train_ids'])} holdout={len(result['holdout_ids'])} status=PROSPECTIVE_ONLY -> {path}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
