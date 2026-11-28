#!/usr/bin/env python3
"""Select the deterministic weak-label subset used by the S-16 final model.

The weak-label cache is append-only. ``--limit 1392`` keeps the first 1392
unique (demand, achievement) rows in file order: the 959 first-round labels
plus the 433 B2/secondary expansion. The later cross-field expansion is
excluded because the ablation in the report shows it lowers frozen-pair AUC.

Usage:
    python scripts/training/select_labels.py --limit 1392
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.training.reranker_data import DATA_DIR, pair_key


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--input",
        default=str(DATA_DIR / "interim" / "s16_weak_labels_v0.1.2.jsonl"),
    )
    parser.add_argument(
        "--output",
        default=str(DATA_DIR / "interim" / "s16_weak_1392.jsonl"),
    )
    parser.add_argument("--limit", type=int, default=1392)
    args = parser.parse_args()

    input_path = Path(args.input)
    output_path = Path(args.output)
    rows: list[dict] = []
    seen: set[str] = set()
    with input_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            if row.get("purpose") != "train":
                continue
            if row.get("relevance_grade") is None:
                continue
            key = pair_key(str(row["demand_id"]), str(row["achievement_id"]))
            if key in seen:
                continue
            seen.add(key)
            rows.append(row)
            if len(rows) >= args.limit:
                break

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"wrote {len(rows)} rows to {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
