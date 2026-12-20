#!/usr/bin/env python3
"""S-22 feedback-driven incremental retraining for the S-16 hybrid reranker.

Combines explicit user feedback (``match_feedback``) and implicit positive
collaboration intents (``intent``) with the baseline 1,392 LLM weak labels
while strictly isolating all frozen evaluation pairs and retrieval queries.

Supports two input modes:
- ``--feedback-file``: read a DB-isomorphic JSONL snapshot (offline / CI).
- ``--dsn``: read ``match_feedback`` and ``intent`` directly from PostgreSQL.

Optional ``--seed-db`` idempotently seeds a JSONL snapshot into a writable
PostgreSQL database (protected by ``backend.db_guard.assert_writable_db``) so
demo/verification environments can display real feedback counts and retraining
results together.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier, LGBMRegressor

ROOT = Path(__file__).resolve().parents[2]
for _extra in (str(ROOT), str(ROOT / "scripts" / "data")):
    if _extra not in sys.path:
        sys.path.insert(0, _extra)

from scripts.training.final_reranker import (
    BASE_CONFIG,
    build_task_matrix,
    component_scores,
    query_pair_metrics,
    score_component,
    task_pairs,
)
from scripts.training.reranker_data import (
    DATA_DIR,
    Dataset,
    load_dataset,
    map_queries_to_demands,
    pair_key,
)
from scripts.training.reranker_eval import (
    b2_score,
    evaluate_pairs,
    evaluate_queries,
    paired_bootstrap_auc_diff,
)
from scripts.training.train_reranker import load_weak_labels

BASELINE_VERSION = "s16-hybrid-v1"
CANDIDATE_VERSION = "s16-hybrid-v2"
MODEL_NAME = "s16-hybrid"
DEFAULT_WEIGHTS = (0.65, 0.15, 0.20)
DEFAULT_SEEDS = list(range(20261129, 20261139))

RATING_TO_GRADE = {
    "useful": 2,
    "neutral": 1,
    "irrelevant": 0,
}

DEFAULT_WEIGHT_CONFIG: dict[str, float] = {
    "weak": 1.0,
    "feedback_useful": 5.0,
    "feedback_neutral": 2.5,
    "feedback_irrelevant": 5.0,
    "intent_confirmed": 3.5,
    "intent_expressed": 2.0,
    "intent_confirm_boost": 1.0,
    "max_weight": 8.0,
}


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def build_strict_exclusion(dataset: Dataset) -> tuple[set[str], set[str]]:
    """Return ``(excluded_pair_keys, unmapped_query_ach_ids)``.

    ``excluded_pair_keys`` covers all 50 frozen human pair labels and all
    360 candidates of demand-anchored retrieval queries.
    ``unmapped_query_ach_ids`` covers candidate achievements referenced by
    unmapped cross-lingual queries (e.g. ``q19``/``q20``) that have no single
    demand anchor.
    """
    excluded_pair_keys = set(dataset.pair_test_keys) | set(dataset.query_pair_keys)
    mapped_queries = map_queries_to_demands(dataset.queries)
    unmapped_query_ach_ids: set[str] = set()
    for query in dataset.queries:
        query_id = str(query.get("query_id"))
        if query_id in mapped_queries:
            continue
        for achievement_id in query.get("candidate_achievement_ids") or []:
            unmapped_query_ach_ids.add(str(achievement_id))
    return excluded_pair_keys, unmapped_query_ach_ids


def load_feedback_from_file(path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Load DB-isomorphic feedback and intent rows from a JSONL snapshot."""
    feedbacks: list[dict[str, Any]] = []
    intents: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line_no, raw in enumerate(fh, start=1):
            line = raw.strip()
            if not line:
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                raise TypeError(f"{path}:{line_no}: expected JSON object")
            record_type = str(row.get("record_type") or "").strip().lower()
            if record_type == "feedback" or (not record_type and "rating" in row):
                feedbacks.append(row)
            elif record_type == "intent" or (not record_type and "status" in row):
                intents.append(row)
            else:
                raise ValueError(f"{path}:{line_no}: unknown record_type {record_type!r}")
    return feedbacks, intents


def load_feedback_from_db(dsn: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read explicit feedback and intents directly from PostgreSQL (read-only)."""
    import psycopg

    feedbacks: list[dict[str, Any]] = []
    intents: list[dict[str, Any]] = []
    with psycopg.connect(dsn, connect_timeout=10) as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT f.feedback_id, f.match_id, m.demand_id, m.achievement_id,
                   f.user_id, f.rating, f.reason_tags, f.comment, f.updated_at
            FROM match_feedback AS f
            JOIN match_score AS m ON m.match_id = f.match_id
            ORDER BY f.updated_at ASC, f.feedback_id ASC
            """
        )
        for row in cur.fetchall():
            feedbacks.append(
                {
                    "record_type": "feedback",
                    "feedback_id": row[0],
                    "match_id": row[1],
                    "demand_id": row[2],
                    "achievement_id": row[3],
                    "user_id": row[4],
                    "rating": row[5],
                    "reason_tags": row[6] or [],
                    "comment": row[7],
                    "updated_at": row[8].isoformat() if hasattr(row[8], "isoformat") else row[8],
                }
            )
        cur.execute(
            """
            SELECT intent_id, demand_id, achievement_id,
                   initiator_user_id, status, note, updated_at
            FROM intent
            ORDER BY updated_at ASC, intent_id ASC
            """
        )
        for row in cur.fetchall():
            intents.append(
                {
                    "record_type": "intent",
                    "intent_id": row[0],
                    "match_id": f"match_{row[1]}_{row[2]}",
                    "demand_id": row[1],
                    "achievement_id": row[2],
                    "initiator_user_id": row[3],
                    "status": row[4],
                    "note": row[5],
                    "updated_at": row[6].isoformat() if hasattr(row[6], "isoformat") else row[6],
                }
            )
    return feedbacks, intents


def seed_feedback_to_db(
    dsn: str,
    feedbacks: list[dict[str, Any]],
    intents: list[dict[str, Any]],
    b2_lookup: dict[str, dict[str, Any]],
) -> dict[str, int]:
    """Idempotently seed a feedback/intent snapshot into a writable dev DB.

    Protected databases listed in ``READONLY_PROTECTED_DBS`` are rejected by
    ``backend.db_guard.assert_writable_db``.
    """
    import psycopg

    from backend.db_guard import assert_writable_db

    assert_writable_db(dsn)
    counts = {"match_scores_inserted": 0, "feedback_upserted": 0, "intent_upserted": 0}
    with psycopg.connect(dsn, connect_timeout=10) as conn:
        with conn.cursor() as cur:
            needed_matches: dict[tuple[str, str], tuple[str, bool]] = {}
            for it in intents:
                did = str(it["demand_id"])
                aid = str(it["achievement_id"])
                mid = str(it.get("match_id") or f"match_{did}_{aid}")
                needed_matches[(did, aid)] = (mid, False)
            for fb in feedbacks:
                did = str(fb["demand_id"])
                aid = str(fb["achievement_id"])
                mid = str(fb.get("match_id") or f"match_{did}_{aid}")
                needed_matches[(did, aid)] = (mid, True)

            resolved_match_ids: dict[tuple[str, str], str] = {}
            for (did, aid), (mid, required_for_fk) in needed_matches.items():
                b2_row = b2_lookup.get(pair_key(did, aid))
                if not b2_row and not required_for_fk:
                    continue
                row_data = b2_row or {}
                cur.execute(
                    """
                    INSERT INTO match_score
                        (match_id, achievement_id, demand_id, total_score, tag_score,
                         semantic_score, llm_score, reason, risk, evidence, model,
                         prompt_version, dataset_version, taxonomy_version,
                         embedding_model_version, is_stale, created_at)
                    VALUES
                        (%s, %s, %s, %s, %s, %s, NULL, %s, NULL, NULL, %s, %s, %s, %s, %s, false, now())
                    ON CONFLICT DO NOTHING
                    """,
                    (
                        mid,
                        aid,
                        did,
                        float(row_data.get("total_score", 0.0)),
                        float(row_data.get("tag_score", 0.0)),
                        float(row_data.get("semantic_score", 0.0)),
                        str(row_data.get("reason") or "B2 规则+向量初筛匹配"),
                        str(row_data.get("model") or "b2"),
                        str(row_data.get("prompt_version") or "b2-rule-v1"),
                        str(row_data.get("dataset_version") or "v0.1.2"),
                        str(row_data.get("taxonomy_version") or "v0.1"),
                        str(
                            row_data.get("embedding_model_version")
                            or "qwen3.7-text-embedding-flash-1024-v1"
                        ),
                    ),
                )
                counts["match_scores_inserted"] += cur.rowcount
                cur.execute(
                    """
                    SELECT match_id
                    FROM match_score
                    WHERE achievement_id = %s AND demand_id = %s
                    ORDER BY created_at DESC, match_id ASC
                    LIMIT 1
                    """,
                    (aid, did),
                )
                existing = cur.fetchone()
                resolved_match_ids[(did, aid)] = str(existing[0]) if existing else mid

            for fb in feedbacks:
                did = str(fb["demand_id"])
                aid = str(fb["achievement_id"])
                mid = resolved_match_ids.get(
                    (did, aid), str(fb.get("match_id") or f"match_{did}_{aid}")
                )
                cur.execute(
                    """
                    INSERT INTO match_feedback
                        (feedback_id, match_id, user_id, rating, reason_tags, comment, updated_at)
                    VALUES
                        (%s, %s, %s, %s, %s::jsonb, %s, now())
                    ON CONFLICT (match_id, user_id) DO UPDATE SET
                        rating = EXCLUDED.rating,
                        reason_tags = EXCLUDED.reason_tags,
                        comment = EXCLUDED.comment,
                        updated_at = now()
                    """,
                    (
                        str(fb["feedback_id"]),
                        mid,
                        str(fb["user_id"]),
                        str(fb["rating"]),
                        json.dumps(fb.get("reason_tags") or [], ensure_ascii=False),
                        fb.get("comment"),
                    ),
                )
                counts["feedback_upserted"] += 1

            for it in intents:
                did = str(it["demand_id"])
                aid = str(it["achievement_id"])
                status = str(it["status"])
                cur.execute(
                    """
                    INSERT INTO intent
                        (intent_id, achievement_id, demand_id, initiator_user_id,
                         status, contact_revealed, note, closed_at, updated_at)
                    VALUES
                        (%s, %s, %s, %s, %s, %s, %s, %s, now())
                    ON CONFLICT (achievement_id, demand_id) DO UPDATE SET
                        status = EXCLUDED.status,
                        contact_revealed = EXCLUDED.contact_revealed,
                        note = EXCLUDED.note,
                        closed_at = EXCLUDED.closed_at,
                        updated_at = now()
                    """,
                    (
                        str(it["intent_id"]),
                        aid,
                        did,
                        str(it["initiator_user_id"]),
                        status,
                        status == "confirmed",
                        it.get("note"),
                        datetime.now(UTC) if status == "closed" else None,
                    ),
                )
                counts["intent_upserted"] += 1
        conn.commit()
    return counts


def _feedback_weight(rating: str, cfg: dict[str, float]) -> float:
    return float(cfg[f"feedback_{rating}"])


def fuse_training_samples(
    weak_rows: list[dict[str, Any]],
    feedbacks: list[dict[str, Any]],
    intents: list[dict[str, Any]],
    dataset: Dataset,
    excluded_pair_keys: set[str],
    unmapped_query_ach_ids: set[str],
    weight_cfg: dict[str, float] | None = None,
) -> tuple[list[dict[str, Any]], np.ndarray, dict[str, Any]]:
    """Merge weak labels with explicit feedback and implicit positive intents.

    Explicit feedback overrides weak labels and takes precedence over implicit
    intents for the same ``(demand_id, achievement_id)``. Non-positive intents
    (``declined`` / ``closed``) are intentionally ignored so business friction
    does not introduce false technical negatives.
    """
    cfg = dict(DEFAULT_WEIGHT_CONFIG)
    if weight_cfg:
        cfg.update(weight_cfg)

    by_key: dict[str, dict[str, Any]] = {}
    for row in weak_rows:
        did = str(row["demand_id"])
        aid = str(row["achievement_id"])
        key = pair_key(did, aid)
        if key in excluded_pair_keys:
            continue
        if did not in dataset.demands or aid not in dataset.achievements:
            continue
        by_key[key] = {
            "demand_id": did,
            "achievement_id": aid,
            "relevance_grade": int(row["relevance_grade"]),
            "source": "weak",
            "sample_weight": float(cfg["weak"]),
        }

    base_weak_rows = len(by_key)
    audit: dict[str, Any] = {
        "base_weak_rows": base_weak_rows,
        "feedback_input_rows": len(feedbacks),
        "intent_input_rows": len(intents),
        "feedback_pairs_used": 0,
        "feedback_rows_used": 0,
        "feedback_overrode_weak": 0,
        "feedback_added_new": 0,
        "intent_pairs_used": 0,
        "intent_boosted_feedback": 0,
        "intent_added_new": 0,
        "ignored_non_positive_intents": 0,
        "excluded_eval_overlaps": 0,
        "excluded_overlap_pairs": [],
        "skipped_unknown_objects": 0,
        "rating_counts": {"useful": 0, "neutral": 0, "irrelevant": 0},
        "reason_tag_counts": {},
    }

    excluded_seen: list[str] = []
    reason_counts: dict[str, int] = defaultdict(int)
    grouped_fb: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)

    for fb in feedbacks:
        did = str(fb.get("demand_id") or "")
        aid = str(fb.get("achievement_id") or "")
        rating = str(fb.get("rating") or "").strip().lower()
        if rating not in RATING_TO_GRADE:
            raise ValueError(f"Unsupported feedback rating: {rating!r}")
        key = pair_key(did, aid)
        if key in excluded_pair_keys or aid in unmapped_query_ach_ids:
            audit["excluded_eval_overlaps"] += 1
            if key not in excluded_seen:
                excluded_seen.append(key)
            continue
        if did not in dataset.demands or aid not in dataset.achievements:
            audit["skipped_unknown_objects"] += 1
            continue
        user_id = str(fb.get("user_id") or "anonymous")
        # Latest record per (pair, user) wins if input contains duplicates.
        grouped_fb[key][user_id] = fb

    for key, user_map in sorted(grouped_fb.items()):
        did, aid = key.split("|", 1)
        grades: list[int] = []
        weights: list[float] = []
        for fb in user_map.values():
            rating = str(fb["rating"]).strip().lower()
            grades.append(RATING_TO_GRADE[rating])
            weights.append(_feedback_weight(rating, cfg))
            audit["feedback_rows_used"] += 1
            audit["rating_counts"][rating] += 1
            for tag in fb.get("reason_tags") or []:
                reason_counts[str(tag)] += 1

        mean_grade = sum(grades) / len(grades)
        final_grade = max(0, min(2, math.floor(mean_grade + 0.5)))
        final_weight = min(cfg["max_weight"], sum(weights) / len(weights))

        if key in by_key:
            audit["feedback_overrode_weak"] += 1
        else:
            audit["feedback_added_new"] += 1
        by_key[key] = {
            "demand_id": did,
            "achievement_id": aid,
            "relevance_grade": final_grade,
            "source": "feedback",
            "sample_weight": float(final_weight),
            "n_voters": len(grades),
        }
        audit["feedback_pairs_used"] += 1

    latest_intents: dict[str, dict[str, Any]] = {}
    for it in intents:
        did = str(it.get("demand_id") or "")
        aid = str(it.get("achievement_id") or "")
        status = str(it.get("status") or "").strip().lower()
        key = pair_key(did, aid)
        if key in excluded_pair_keys or aid in unmapped_query_ach_ids:
            audit["excluded_eval_overlaps"] += 1
            if key not in excluded_seen:
                excluded_seen.append(key)
            continue
        if did not in dataset.demands or aid not in dataset.achievements:
            audit["skipped_unknown_objects"] += 1
            continue
        if status not in ("confirmed", "expressed"):
            audit["ignored_non_positive_intents"] += 1
            continue
        prev = latest_intents.get(key)
        # Prefer confirmed over expressed when multiple events exist for a pair.
        if prev is None or (prev.get("status") != "confirmed" and status == "confirmed"):
            latest_intents[key] = it

    for key, it in sorted(latest_intents.items()):
        did, aid = key.split("|", 1)
        status = str(it["status"]).strip().lower()
        existing = by_key.get(key)
        if existing is not None and existing.get("source") == "feedback":
            if status == "confirmed" and existing["relevance_grade"] >= 1:
                existing["sample_weight"] = min(
                    cfg["max_weight"],
                    float(existing["sample_weight"]) + float(cfg["intent_confirm_boost"]),
                )
                audit["intent_boosted_feedback"] += 1
            continue
        grade = 2 if status == "confirmed" else 1
        weight = (
            float(cfg["intent_confirmed"])
            if status == "confirmed"
            else float(cfg["intent_expressed"])
        )
        if existing is None:
            audit["intent_added_new"] += 1
        by_key[key] = {
            "demand_id": did,
            "achievement_id": aid,
            "relevance_grade": grade,
            "source": "intent",
            "sample_weight": weight,
        }
        audit["intent_pairs_used"] += 1

    fused_rows = [by_key[k] for k in sorted(by_key)]

    # Hard zero-contamination assertions before any model touches the data.
    final_keys = {pair_key(r["demand_id"], r["achievement_id"]) for r in fused_rows}
    leaked_pairs = final_keys & excluded_pair_keys
    if leaked_pairs:
        raise AssertionError(
            f"Frozen evaluation pair leaked into training set: {sorted(leaked_pairs)[:5]}"
        )
    feedback_ach_ids = {
        r["achievement_id"] for r in fused_rows if r.get("source") in ("feedback", "intent")
    }
    leaked_unmapped = feedback_ach_ids & unmapped_query_ach_ids
    if leaked_unmapped:
        raise AssertionError(
            "Unmapped evaluation query candidate leaked into feedback set: "
            f"{sorted(leaked_unmapped)[:5]}"
        )

    audit["excluded_overlap_pairs"] = sorted(excluded_seen)
    audit["reason_tag_counts"] = dict(sorted(reason_counts.items()))
    audit["fused_total_rows"] = len(fused_rows)
    sample_weights = np.asarray([float(r["sample_weight"]) for r in fused_rows], dtype=float)
    return fused_rows, sample_weights, audit


def build_weighted_matrix(
    dataset: Dataset,
    rows: list[dict[str, Any]],
) -> tuple[pd.DataFrame, np.ndarray, np.ndarray, list[str]]:
    feature_names: list[str] | None = None
    matrix: list[dict[str, float]] = []
    y_binary: list[int] = []
    y_grade: list[int] = []
    groups: list[str] = []
    for row in rows:
        did = str(row["demand_id"])
        aid = str(row["achievement_id"])
        feats = dataset.features(did, aid)
        if feature_names is None:
            feature_names = sorted(feats)
        matrix.append(feats)
        grade = int(row["relevance_grade"])
        y_binary.append(1 if grade >= 1 else 0)
        y_grade.append(grade)
        groups.append(did)
    if feature_names is None:
        raise ValueError("No training rows available after fusion")
    return (
        pd.DataFrame(matrix, columns=feature_names),
        np.asarray(y_binary, dtype=int),
        np.asarray(y_grade, dtype=float),
        groups,
    )


def fit_weighted_models(
    X: pd.DataFrame,
    y_binary: np.ndarray,
    y_grade: np.ndarray,
    sample_weights: np.ndarray,
    seeds: list[int],
) -> tuple[list[LGBMClassifier], list[LGBMRegressor]]:
    """Train 10-seed binary + regression LightGBM ensembles with sample weights."""
    binary_models: list[LGBMClassifier] = []
    regression_models: list[LGBMRegressor] = []
    for seed in seeds:
        config = dict(BASE_CONFIG)
        config["random_state"] = seed
        binary = LGBMClassifier(objective="binary", **config)
        binary.fit(X, y_binary, sample_weight=sample_weights)
        binary_models.append(binary)
        regression = LGBMRegressor(objective="regression", **config)
        regression.fit(X, y_grade, sample_weight=sample_weights)
        regression_models.append(regression)
    return binary_models, regression_models


def _evaluate_bundle(
    dataset: Dataset,
    binary_models: list[LGBMClassifier],
    regression_models: list[LGBMRegressor],
    features: list[str],
    weights: tuple[float, float, float],
    tasks: list[tuple[str, str]],
    X_tasks: pd.DataFrame,
    b2_pair_auc: float,
    b2_query_ndcg: float,
) -> dict[str, Any]:
    comps = component_scores(binary_models, regression_models, X_tasks, tasks, dataset)
    score_fn = score_component(comps, weights)
    pairs = evaluate_pairs(dataset, score_fn)
    queries = evaluate_queries(dataset, score_fn)
    query_pairs = query_pair_metrics(dataset, score_fn)

    seed_pair_aucs: list[float] = []
    seed_query_ndcgs: list[float] = []
    for seed_idx in range(len(binary_models)):
        s_fn = score_component(comps, weights, seed=seed_idx)
        seed_pair_aucs.append(evaluate_pairs(dataset, s_fn)["auc"])
        seed_query_ndcgs.append(evaluate_queries(dataset, s_fn)["mean_ndcg_at_10"])

    return {
        "score_fn": score_fn,
        "pairs": pairs,
        "queries": queries,
        "query_pairs": query_pairs,
        "seed_pair_aucs": seed_pair_aucs,
        "seed_query_ndcgs": seed_query_ndcgs,
        "seed_pair_auc_mean": float(np.nanmean(seed_pair_aucs)),
        "seed_pair_auc_std": float(np.nanstd(seed_pair_aucs)),
        "seed_query_ndcg_mean": float(np.nanmean(seed_query_ndcgs)),
        "seed_query_ndcg_std": float(np.nanstd(seed_query_ndcgs)),
        "seed_positive_pair_auc": int(sum(1 for v in seed_pair_aucs if v > b2_pair_auc)),
        "seed_positive_query_ndcg": int(sum(1 for v in seed_query_ndcgs if v > b2_query_ndcg)),
    }


def _error_mode_diagnostics(
    dataset: Dataset,
    v1_bundle: tuple[list[LGBMClassifier], list[LGBMRegressor], list[str]],
    v2_bundle: tuple[list[LGBMClassifier], list[LGBMRegressor], list[str]],
    weights: tuple[float, float, float],
    excluded_pair_keys: set[str],
    feedback_keys: set[str],
    weak_keys: set[str],
) -> dict[str, Any]:
    """Compare v1 vs v2 scores on non-eval/non-feedback and strictly unseen slices."""
    diag_tasks: dict[str, tuple[str, str]] = {}
    slice_keys: dict[str, list[str]] = {
        "truly_unseen_b2_reviews": [],
        "truly_unseen_b2_material_conflict": [],
        "truly_unseen_b2_trl_gap_ge2": [],
        "truly_unseen_b2_clean_article": [],
        "non_eval_b2_reviews": [],
        "non_eval_b2_material_conflict": [],
        "non_eval_b2_trl_gap_ge2": [],
        "non_eval_b2_clean_article": [],
        "frozen_pair_reviews": [],
    }
    for pair in dataset.pairs:
        did = str(pair["demand_id"])
        aid = str(pair["achievement_id"])
        if dataset.achievements[aid].get("type") == "review":
            key = pair_key(did, aid)
            diag_tasks[key] = (did, aid)
            slice_keys["frozen_pair_reviews"].append(key)

    for key, row in dataset.b2.items():
        if key in excluded_pair_keys or key in feedback_keys:
            continue
        is_unseen = key not in weak_keys
        did = str(row["demand_id"])
        aid = str(row["achievement_id"])
        feats = dataset.features(did, aid)
        matched = False
        if dataset.achievements[aid].get("type") == "review":
            slice_keys["non_eval_b2_reviews"].append(key)
            if is_unseen:
                slice_keys["truly_unseen_b2_reviews"].append(key)
            matched = True
        if feats["material_conflict"] > 0:
            slice_keys["non_eval_b2_material_conflict"].append(key)
            if is_unseen:
                slice_keys["truly_unseen_b2_material_conflict"].append(key)
            matched = True
        if not math.isnan(feats["trl_gap"]) and feats["trl_gap"] >= 2:
            slice_keys["non_eval_b2_trl_gap_ge2"].append(key)
            if is_unseen:
                slice_keys["truly_unseen_b2_trl_gap_ge2"].append(key)
            matched = True
        if (
            dataset.achievements[aid].get("type") == "article"
            and feats["material_conflict"] == 0
            and not math.isnan(feats["trl_gap"])
            and feats["trl_gap"] <= 1
        ):
            slice_keys["non_eval_b2_clean_article"].append(key)
            if is_unseen:
                slice_keys["truly_unseen_b2_clean_article"].append(key)
            matched = True
        if matched:
            diag_tasks[key] = (did, aid)

    task_list = list(diag_tasks.values())
    if not task_list:
        return {
            name: {"n": 0, "v1_mean": None, "v2_mean": None, "delta": None}
            for name in slice_keys
        }

    v1_bin, v1_reg, v1_feats = v1_bundle
    v2_bin, v2_reg, v2_feats = v2_bundle
    X_v2 = build_task_matrix(dataset, task_list, v2_feats)
    X_v1 = X_v2 if v1_feats == v2_feats else build_task_matrix(dataset, task_list, v1_feats)
    comps_v1 = component_scores(v1_bin, v1_reg, X_v1, task_list, dataset)
    comps_v2 = component_scores(v2_bin, v2_reg, X_v2, task_list, dataset)
    s1_fn = score_component(comps_v1, weights)
    s2_fn = score_component(comps_v2, weights)

    report: dict[str, Any] = {}
    for name, keys in slice_keys.items():
        if not keys:
            report[name] = {"n": 0, "v1_mean": None, "v2_mean": None, "delta": None}
            continue
        v1_arr = np.asarray([float(s1_fn(*diag_tasks[k])) for k in keys], dtype=float)
        v2_arr = np.asarray([float(s2_fn(*diag_tasks[k])) for k in keys], dtype=float)
        report[name] = {
            "n": len(keys),
            "v1_mean": float(v1_arr.mean()),
            "v2_mean": float(v2_arr.mean()),
            "delta": float(v2_arr.mean() - v1_arr.mean()),
        }
    return report


def _write_json_lf(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    path.write_bytes(text.encode("utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--labels", default=None, help="base weak-label JSONL (default: s16_weak_1392.jsonl)")
    parser.add_argument("--feedback-file", default=None, help="DB-isomorphic feedback/intent JSONL snapshot")
    parser.add_argument("--dsn", default=None, help="read feedback/intent directly from PostgreSQL")
    parser.add_argument(
        "--seed-db",
        action="store_true",
        help="idempotently seed --feedback-file into the database given by --dsn (non-protected DB only)",
    )
    parser.add_argument("--v1-model", default=None, help="baseline s16-v1 joblib path")
    parser.add_argument("--output-model", default=None)
    parser.add_argument("--output-metrics", default=None)
    parser.add_argument("--write-manifest", default=None)
    parser.add_argument("--seeds", type=int, default=10)
    args = parser.parse_args()

    data_dir = Path(args.data_dir) if args.data_dir else DATA_DIR
    dataset = load_dataset(data_dir)
    weak_path = Path(args.labels) if args.labels else data_dir / "interim" / "s16_weak_1392.jsonl"
    weak_rows = load_weak_labels(weak_path)
    excluded_pair_keys, unmapped_query_ach_ids = build_strict_exclusion(dataset)

    feedback_source = ""
    if args.feedback_file:
        fb_path = Path(args.feedback_file)
        feedbacks, intents = load_feedback_from_file(fb_path)
        feedback_source = fb_path.name
        if args.seed_db:
            if not args.dsn:
                raise SystemExit("--seed-db requires --dsn")
            seed_counts = seed_feedback_to_db(args.dsn, feedbacks, intents, dataset.b2)
            print(f"seeded database: {seed_counts}")
    elif args.dsn:
        feedbacks, intents = load_feedback_from_db(args.dsn)
        feedback_source = "postgresql"
    else:
        manifest_fb = data_dir / "manifests" / "feedback_annotations_s22_v0.1.2.jsonl"
        default_fb = data_dir / "interim" / "s22_feedback_snapshot.jsonl"
        chosen = manifest_fb if manifest_fb.exists() else default_fb
        if not chosen.exists():
            raise SystemExit(
                f"No feedback source found. Pass --dsn or --feedback-file "
                f"(checked {manifest_fb} and {default_fb})."
            )
        feedbacks, intents = load_feedback_from_file(chosen)
        feedback_source = chosen.name

    fused_rows, sample_weights, audit = fuse_training_samples(
        weak_rows=weak_rows,
        feedbacks=feedbacks,
        intents=intents,
        dataset=dataset,
        excluded_pair_keys=excluded_pair_keys,
        unmapped_query_ach_ids=unmapped_query_ach_ids,
    )
    print(
        f"fusion complete: weak={audit['base_weak_rows']} "
        f"fb_rows={audit['feedback_rows_used']} ({audit['feedback_pairs_used']} pairs) "
        f"intent_pairs={audit['intent_pairs_used']} "
        f"excluded_overlaps={audit['excluded_eval_overlaps']} "
        f"fused_total={audit['fused_total_rows']}"
    )

    X_v2, y_bin_v2, y_grade_v2, _ = build_weighted_matrix(dataset, fused_rows)
    features = list(X_v2.columns)
    seeds = list(range(20261129, 20261129 + args.seeds))

    # Load or recreate s16-v1 baseline.
    v1_path = Path(args.v1_model) if args.v1_model else data_dir / "interim" / "s16_final_model.joblib"
    if v1_path.exists():
        v1_bundle = joblib.load(v1_path)
        v1_binary = list(v1_bundle["binary_models"])
        v1_reg = list(v1_bundle["regression_models"])
        v1_features = list(v1_bundle["features"])
        weights = tuple(float(v) for v in v1_bundle["weights"])
        print(f"loaded baseline {BASELINE_VERSION} from {v1_path.name}")
    else:
        print(f"baseline bundle missing; retraining {BASELINE_VERSION} on weak labels")
        X_v1, y_bin_v1, y_grade_v1, _ = build_weighted_matrix(dataset, weak_rows)
        v1_features = list(X_v1.columns)
        weights = DEFAULT_WEIGHTS
        v1_binary, v1_reg = fit_weighted_models(
            X_v1, y_bin_v1, y_grade_v1, np.ones(len(weak_rows), dtype=float), seeds
        )

    print(f"training {CANDIDATE_VERSION} ({len(seeds)} seeds, sample_weighted)")
    v2_binary, v2_reg = fit_weighted_models(X_v2, y_bin_v2, y_grade_v2, sample_weights, seeds)

    tasks = task_pairs(dataset)
    X_tasks = build_task_matrix(dataset, tasks, features)
    X_tasks_v1 = X_tasks if v1_features == features else build_task_matrix(dataset, tasks, v1_features)

    b2_pairs = evaluate_pairs(dataset, b2_score(dataset))
    b2_queries = evaluate_queries(dataset, b2_score(dataset))
    b2_query_pairs = query_pair_metrics(dataset, b2_score(dataset))

    v1_eval = _evaluate_bundle(
        dataset, v1_binary, v1_reg, v1_features, weights, tasks, X_tasks_v1,
        b2_pairs["auc"], b2_queries["mean_ndcg_at_10"],
    )
    v2_eval = _evaluate_bundle(
        dataset, v2_binary, v2_reg, features, weights, tasks, X_tasks,
        b2_pairs["auc"], b2_queries["mean_ndcg_at_10"],
    )

    pair_y = [1 if int(p["relevance_grade"]) >= 1 else 0 for p in dataset.pairs]
    pair_s_b2 = [float(r["score"]) for r in b2_pairs["rows"]]
    pair_s_v1 = [float(r["score"]) for r in v1_eval["pairs"]["rows"]]
    pair_s_v2 = [float(r["score"]) for r in v2_eval["pairs"]["rows"]]

    boot_50_v2_vs_v1 = paired_bootstrap_auc_diff(pair_y, pair_s_v2, pair_s_v1)
    boot_50_v2_vs_b2 = paired_bootstrap_auc_diff(pair_y, pair_s_v2, pair_s_b2)

    # 360 demand-anchored query candidate pair arrays for bootstrap CI.
    qmap = map_queries_to_demands(dataset.queries)
    qp_y: list[int] = []
    qp_b2: list[float] = []
    qp_v1: list[float] = []
    qp_v2: list[float] = []
    b2_fn = b2_score(dataset)
    for query in dataset.queries:
        did = qmap.get(str(query["query_id"]))
        if not did:
            continue
        grades = query.get("relevance_grades") or {}
        for aid in query.get("candidate_achievement_ids") or []:
            aid_s = str(aid)
            qp_y.append(1 if int(grades.get(aid_s, 0)) >= 1 else 0)
            qp_b2.append(float(b2_fn(did, aid_s)))
            qp_v1.append(float(v1_eval["score_fn"](did, aid_s)))
            qp_v2.append(float(v2_eval["score_fn"](did, aid_s)))

    boot_360_v2_vs_v1 = paired_bootstrap_auc_diff(qp_y, qp_v2, qp_v1)
    boot_360_v2_vs_b2 = paired_bootstrap_auc_diff(qp_y, qp_v2, qp_b2)

    q_v1_rows = {r["query_id"]: r["ndcg_at_10"] for r in v1_eval["queries"]["rows"]}
    q_v2_rows = {r["query_id"]: r["ndcg_at_10"] for r in v2_eval["queries"]["rows"]}
    q_b2_rows = {r["query_id"]: r["ndcg_at_10"] for r in b2_queries["rows"]}
    query_deltas = []
    wins, ties, losses = 0, 0, 0
    for qid in sorted(q_v1_rows):
        d_val = q_v2_rows[qid] - q_v1_rows[qid]
        if d_val > 1e-9:
            wins += 1
        elif d_val < -1e-9:
            losses += 1
        else:
            ties += 1
        query_deltas.append(
            {
                "query_id": qid,
                "b2_ndcg_at_10": q_b2_rows[qid],
                "v1_ndcg_at_10": q_v1_rows[qid],
                "v2_ndcg_at_10": q_v2_rows[qid],
                "delta_v2_minus_v1": d_val,
            }
        )

    fb_keys = {
        pair_key(r["demand_id"], r["achievement_id"])
        for r in fused_rows
        if r.get("source") in ("feedback", "intent")
    }
    weak_keys = {
        pair_key(str(r["demand_id"]), str(r["achievement_id"]))
        for r in weak_rows
    }
    diagnostics = _error_mode_diagnostics(
        dataset,
        (v1_binary, v1_reg, v1_features),
        (v2_binary, v2_reg, features),
        weights,
        excluded_pair_keys,
        fb_keys,
        weak_keys,
    )

    out_model = Path(args.output_model) if args.output_model else data_dir / "interim" / "s16_v2_model.joblib"
    out_metrics = Path(args.output_metrics) if args.output_metrics else data_dir / "interim" / "s16_v2_metrics.json"
    out_manifest = (
        Path(args.write_manifest)
        if args.write_manifest
        else data_dir / "manifests" / "training_s22_v0.1.2.json"
    )

    out_model.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(
        {
            "model": MODEL_NAME,
            "version": CANDIDATE_VERSION,
            "binary_models": v2_binary,
            "regression_models": v2_reg,
            "features": features,
            "weights": weights,
            "trained_at": _now_iso(),
            "dataset_version": "v0.1.2",
        },
        out_model,
    )

    v1_pair_auc = float(v1_eval["pairs"]["auc"])
    v2_pair_auc = float(v2_eval["pairs"]["auc"])
    v1_qp_auc = float(v1_eval["query_pairs"]["auc"])
    v2_qp_auc = float(v2_eval["query_pairs"]["auc"])
    v1_ndcg = float(v1_eval["queries"]["mean_ndcg_at_10"])
    v2_ndcg = float(v2_eval["queries"]["mean_ndcg_at_10"])

    metrics_payload: dict[str, Any] = {
        "created_at": _now_iso(),
        "task": "S-22",
        "dataset_version": "v0.1.2",
        "model": MODEL_NAME,
        "baseline_version": BASELINE_VERSION,
        "candidate_version": CANDIDATE_VERSION,
        "feedback_source": feedback_source,
        "weights": {"binary": weights[0], "regression": weights[1], "b2": weights[2]},
        "sample_weight_config": DEFAULT_WEIGHT_CONFIG,
        "seeds": seeds,
        "audit": audit,
        "b2": {
            "pairs": {k: v for k, v in b2_pairs.items() if k != "rows"},
            "query_pairs": b2_query_pairs,
            "queries": {k: v for k, v in b2_queries.items() if k != "rows"},
        },
        "v1": {
            "pairs": {k: v for k, v in v1_eval["pairs"].items() if k != "rows"},
            "query_pairs": v1_eval["query_pairs"],
            "queries": {k: v for k, v in v1_eval["queries"].items() if k != "rows"},
            "seed_pair_auc_mean": v1_eval["seed_pair_auc_mean"],
            "seed_pair_auc_std": v1_eval["seed_pair_auc_std"],
            "seed_query_ndcg_mean": v1_eval["seed_query_ndcg_mean"],
            "seed_query_ndcg_std": v1_eval["seed_query_ndcg_std"],
            "seed_positive_pair_auc": v1_eval["seed_positive_pair_auc"],
            "seed_positive_query_ndcg": v1_eval["seed_positive_query_ndcg"],
        },
        "v2": {
            "pairs": {k: v for k, v in v2_eval["pairs"].items() if k != "rows"},
            "query_pairs": v2_eval["query_pairs"],
            "queries": {k: v for k, v in v2_eval["queries"].items() if k != "rows"},
            "seed_pair_auc_mean": v2_eval["seed_pair_auc_mean"],
            "seed_pair_auc_std": v2_eval["seed_pair_auc_std"],
            "seed_query_ndcg_mean": v2_eval["seed_query_ndcg_mean"],
            "seed_query_ndcg_std": v2_eval["seed_query_ndcg_std"],
            "seed_positive_pair_auc": v2_eval["seed_positive_pair_auc"],
            "seed_positive_query_ndcg": v2_eval["seed_positive_query_ndcg"],
        },
        "comparison": {
            "pair_auc_delta": v2_pair_auc - v1_pair_auc,
            "query_pair_auc_delta": v2_qp_auc - v1_qp_auc,
            "query_ndcg_at_10_delta": v2_ndcg - v1_ndcg,
            "query_wins_vs_v1": wins,
            "query_ties_vs_v1": ties,
            "query_losses_vs_v1": losses,
            "bootstrap_50_v2_minus_v1": boot_50_v2_vs_v1,
            "bootstrap_50_v2_minus_b2": boot_50_v2_vs_b2,
            "bootstrap_360_v2_minus_v1": boot_360_v2_vs_v1,
            "bootstrap_360_v2_minus_b2": boot_360_v2_vs_b2,
        },
        "query_deltas": query_deltas,
        "error_mode_diagnostics": diagnostics,
    }
    _write_json_lf(out_metrics, metrics_payload)

    manifest_payload: dict[str, Any] = {
        "sprint": "2026-12-20",
        "task": "S-22",
        "stage": "feedback-retraining",
        "status": "success",
        "dataset_version": "v0.1.2",
        "taxonomy_version": "v0.1",
        "embedding_model_version": "qwen3.7-text-embedding-flash-1024-v1",
        "baseline_version": BASELINE_VERSION,
        "candidate_version": CANDIDATE_VERSION,
        "feedback_source": feedback_source,
        "features": len(features),
        "weights": list(weights),
        "seeds": seeds,
        "audit": audit,
        "metrics": {
            "frozen_50_pairs": {
                "b2_auc": round(b2_pairs["auc"], 4),
                "v1_auc": round(v1_pair_auc, 4),
                "v2_auc": round(v2_pair_auc, 4),
                "delta_v2_minus_v1": round(v2_pair_auc - v1_pair_auc, 4),
                "bootstrap_v2_minus_v1": boot_50_v2_vs_v1,
                "bootstrap_v2_minus_b2": boot_50_v2_vs_b2,
            },
            "aux_360_pairs": {
                "b2_auc": round(b2_query_pairs["auc"], 4),
                "v1_auc": round(v1_qp_auc, 4),
                "v2_auc": round(v2_qp_auc, 4),
                "delta_v2_minus_v1": round(v2_qp_auc - v1_qp_auc, 4),
                "bootstrap_v2_minus_v1": boot_360_v2_vs_v1,
                "bootstrap_v2_minus_b2": boot_360_v2_vs_b2,
            },
            "query_ndcg_at_10": {
                "b2": round(b2_queries["mean_ndcg_at_10"], 4),
                "v1": round(v1_ndcg, 4),
                "v2": round(v2_ndcg, 4),
                "delta_v2_minus_v1": round(v2_ndcg - v1_ndcg, 4),
                "wins_vs_v1": wins,
                "ties_vs_v1": ties,
                "losses_vs_v1": losses,
            },
        },
        "error_mode_diagnostics": diagnostics,
        "artifacts": {
            "feedback_annotations": "data/manifests/feedback_annotations_s22_v0.1.2.jsonl",
            "model_local": "data/interim/s16_v2_model.joblib (not committed)",
            "metrics_local": "data/interim/s16_v2_metrics.json (not committed)",
            "report": "docs/09-项目管理/训练实验_反馈迭代reranker_2026-12-20.md",
        },
    }
    _write_json_lf(out_manifest, manifest_payload)

    print("\n=== S-22 FEEDBACK RETRAINING SUMMARY ===")
    print(f"50 pairs AUC:  B2={b2_pairs['auc']:.4f} | v1={v1_pair_auc:.4f} | v2={v2_pair_auc:.4f} ({v2_pair_auc - v1_pair_auc:+.4f})")
    print(f"360 pairs AUC: B2={b2_query_pairs['auc']:.4f} | v1={v1_qp_auc:.4f} | v2={v2_qp_auc:.4f} ({v2_qp_auc - v1_qp_auc:+.4f})")
    print(f"18q nDCG@10:   B2={b2_queries['mean_ndcg_at_10']:.4f} | v1={v1_ndcg:.4f} | v2={v2_ndcg:.4f} ({v2_ndcg - v1_ndcg:+.4f}) [W/T/L={wins}/{ties}/{losses}]")
    print(f"diagnostics: {json.dumps(diagnostics, ensure_ascii=False)}")
    print(f"saved model={out_model} metrics={out_metrics} manifest={out_manifest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
