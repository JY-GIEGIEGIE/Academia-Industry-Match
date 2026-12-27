#!/usr/bin/env python3
"""Backfill reranker_score for existing match_score rows (S-16, dev DB only).

Run migration 0006 first. B2/P1 `total_score` is never changed; this script
only fills `reranker_score`, `reranker_model`, `reranker_version`.

Examples:
    python scripts/training/backfill_reranker_scores.py --dry-run
    python scripts/training/backfill_reranker_scores.py --match-id match_dem_005_ach_openalex_W4200428349
    python scripts/training/backfill_reranker_scores.py
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import psycopg
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
for extra in (str(ROOT), str(ROOT / "scripts" / "data")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from backend.db_guard import assert_writable_db
from backend.services import match_loader
from backend.services.reranker import (
    RERANKER_MODEL_NAME,
    RERANKER_VERSION,
    HybridRerankerRuntime,
)


def _default_data_dir() -> Path:
    return Path(os.getenv("AIM_DATA_DIR", str(ROOT / "data")))


def _default_model_path(data_dir: Path) -> Path:
    raw = os.getenv("RERANKER_MODEL_PATH", "").strip()
    return Path(raw) if raw else data_dir / "interim" / "s16_final_model.joblib"


def _resolve_dsn(explicit: str | None) -> str:
    load_dotenv()
    dsn = explicit or os.getenv("DATABASE_URL", "").strip()
    if not dsn:
        raise SystemExit("DATABASE_URL 未设置；请传 --dsn 或在 .env 配置")
    # assert_writable_db 同时负责「库名缺失」与「只读保护库」两种拒绝。
    try:
        assert_writable_db(dsn)
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from None
    return dsn


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dsn", default=None)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--model-path", default=None)
    parser.add_argument("--match-id", action="append", default=[])
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    data_dir = Path(args.data_dir) if args.data_dir else _default_data_dir()
    model_path = (
        Path(args.model_path) if args.model_path else _default_model_path(data_dir)
    )
    if not model_path.exists():
        raise SystemExit(f"模型不存在：{model_path}")
    dsn = _resolve_dsn(args.dsn)

    runtime = HybridRerankerRuntime(data_dir, model_path)
    with psycopg.connect(dsn, connect_timeout=10) as conn:
        columns = {
            row[0]
            for row in conn.execute(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = 'match_score'
                  AND column_name IN (
                      'reranker_score', 'reranker_model', 'reranker_version'
                  )
                """
            ).fetchall()
        }
        if len(columns) != 3:
            raise SystemExit(
                "match_score 缺少 reranker 列；请先应用 migrations/0006_reranker_scores.sql"
            )

        where = ["1=1"] if args.overwrite else ["reranker_score IS NULL"]
        params: list[object] = []
        if args.match_id:
            where.append("match_id = ANY(%s)")
            params.append(args.match_id)
        query = f"""
            SELECT match_id, demand_id, achievement_id,
                   total_score, tag_score, semantic_score
            FROM match_score
            WHERE {" AND ".join(where)}
            ORDER BY match_id
        """
        if args.limit:
            query += " LIMIT %s"
            params.append(args.limit)
        rows = conn.execute(query, params).fetchall()
        if not rows:
            print("没有需要回填的 match_score 行")
            return 0

        pairs = [(str(row[1]), str(row[2])) for row in rows]
        live_matches = [
            {
                "match_id": str(row[0]),
                "demand_id": str(row[1]),
                "achievement_id": str(row[2]),
                "total_score": float(row[3] or 0.0),
                "tag_score": float(row[4] or 0.0),
                "semantic_score": float(row[5] or 0.0),
            }
            for row in rows
        ]
        # Only load dynamic DB inputs when at least one row isn't in static v0.1.2.
        has_dynamic = any(
            d not in runtime.dataset.demands or a not in runtime.dataset.achievements
            for d, a in pairs
        )
        if has_dynamic or not runtime.dataset.b2:
            inputs = match_loader.load_matching_inputs(conn)
            scores = runtime.score_pairs(pairs, matches=live_matches, inputs=inputs)
        else:
            scores = runtime.score_pairs(pairs)
        updates = []
        skipped = 0
        version = str(getattr(runtime, "version", RERANKER_VERSION))
        for index, row in enumerate(rows):
            if index not in scores:
                skipped += 1
                continue
            updates.append(
                (
                    round(scores[index] * 100.0, 2),
                    RERANKER_MODEL_NAME,
                    version,
                    row[0],
                )
            )

        print(
            f"rows={len(rows)} scored={len(updates)} skipped={skipped} "
            f"dry_run={args.dry_run}"
        )
        if args.dry_run:
            for item in updates[:20]:
                print(item)
            return 0

        if updates:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    UPDATE match_score
                    SET reranker_score = %s,
                        reranker_model = %s,
                        reranker_version = %s
                    WHERE match_id = %s
                    """,
                    updates,
                )
        conn.commit()
        print(f"updated {len(updates)} match_score rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
