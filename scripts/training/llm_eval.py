#!/usr/bin/env python3
"""Run the same pointwise LLM grader on the frozen test pairs and query lists.

This is the zero-shot LLM baseline used by S-16. It never writes training
labels; results go to ``s16_eval_labels_v0.1.2.jsonl`` and are only used for
the final comparison table.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
for extra in (str(ROOT), str(ROOT / "scripts" / "data")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from scripts.common.llm_client import DashScopeClient
from scripts.training.reranker_data import (
    DATA_DIR,
    load_dataset,
    map_queries_to_demands,
    pair_key,
)
from scripts.training.weak_labels import label_one


def _load_eval_cache(path: Path) -> dict[str, dict[str, Any]]:
    cache: dict[str, dict[str, Any]] = {}
    if not path.exists():
        return cache
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            if row.get("relevance_grade") is None:
                continue
            cache[pair_key(str(row["demand_id"]), str(row["achievement_id"]))] = row
    return cache


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--workers", type=int, default=10)
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    data_dir = Path(args.data_dir) if args.data_dir else DATA_DIR
    dataset = load_dataset(data_dir)
    query_demands = map_queries_to_demands(dataset.queries)

    tasks: dict[str, tuple[str, str, str]] = {}
    for pair in dataset.pairs:
        demand_id = str(pair["demand_id"])
        achievement_id = str(pair["achievement_id"])
        tasks[pair_key(demand_id, achievement_id)] = (
            demand_id,
            achievement_id,
            "test_pair",
        )
    for query in dataset.queries:
        demand_id = query_demands.get(str(query["query_id"]))
        if not demand_id:
            continue
        for achievement_id in query.get("candidate_achievement_ids") or []:
            achievement_id = str(achievement_id)
            tasks.setdefault(
                pair_key(demand_id, achievement_id),
                (demand_id, achievement_id, "query"),
            )

    cache_path = data_dir / "interim" / "s16_eval_labels_v0.1.2.jsonl"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache = _load_eval_cache(cache_path)
    todo = [key for key in tasks if key not in cache]
    if args.limit:
        todo = todo[: args.limit]
    print(
        f"eval pairs={len(tasks)} cached={len(cache)} todo={len(todo)} "
        f"output={cache_path}"
    )
    if not todo:
        return 0

    client = DashScopeClient()
    lock = threading.Lock()
    completed = 0
    errors = 0
    with (
        cache_path.open("a", encoding="utf-8") as out,
        ThreadPoolExecutor(max_workers=args.workers) as pool,
    ):
        futures = {
            pool.submit(
                label_one,
                dataset,
                tasks[key][0],
                tasks[key][1],
                tasks[key][2],
                client,
                "eval",
            ): key
            for key in todo
        }
        for future in as_completed(futures):
            row = future.result()
            with lock:
                out.write(json.dumps(row, ensure_ascii=False) + "\n")
                out.flush()
                completed += 1
                if row.get("relevance_grade") is None:
                    errors += 1
                if completed % 25 == 0 or completed == len(todo):
                    print(f"  {completed}/{len(todo)} labelled, errors={errors}")
    print(f"done; errors={errors}")
    return 0 if errors == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
