#!/usr/bin/env python3
"""S-16 evaluation helpers: pair AUC/accuracy and query nDCG@10."""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable
from typing import Any

import numpy as np
from sklearn.metrics import roc_auc_score

from scripts.training.reranker_data import (
    Dataset,
    map_queries_to_demands,
    pair_key,
)


def safe_auc(y: list[int] | np.ndarray, scores: list[float] | np.ndarray) -> float:
    y = np.asarray(y, dtype=int)
    scores = np.asarray(scores, dtype=float)
    if len(y) == 0 or len(set(y.tolist())) < 2:
        return float("nan")
    return float(roc_auc_score(y, scores))


def accuracy_at(
    y: list[int] | np.ndarray,
    scores: list[float] | np.ndarray,
    threshold: float,
) -> float:
    y = np.asarray(y, dtype=int)
    pred = (np.asarray(scores, dtype=float) >= threshold).astype(int)
    return float((pred == y).mean()) if len(y) else float("nan")


def best_threshold(
    y: list[int] | np.ndarray,
    scores: list[float] | np.ndarray,
) -> tuple[float, float]:
    """Return (threshold, accuracy) maximizing accuracy on the given labels."""
    y = np.asarray(y, dtype=int)
    scores = np.asarray(scores, dtype=float)
    if len(y) == 0:
        return 0.5, float("nan")
    candidates = sorted({float(x) for x in scores})
    if len(candidates) == 1:
        return candidates[0], float((y == int(candidates[0] >= 0.5)).mean())
    thresholds = [candidates[0] - 1e-9]
    thresholds += [(a + b) / 2.0 for a, b in itertools.pairwise(candidates)]
    thresholds.append(candidates[-1] + 1e-9)
    best_t, best_acc = thresholds[0], -1.0
    for threshold in thresholds:
        acc = accuracy_at(y, scores, threshold)
        if acc > best_acc:
            best_t, best_acc = threshold, acc
    return float(best_t), float(best_acc)


def ndcg_at_k(grades: list[int], scores: list[float], k: int = 10) -> float:
    if not grades:
        return float("nan")
    order = sorted(
        range(len(grades)),
        key=lambda i: (-float(scores[i]), i),
    )[: min(k, len(grades))]
    dcg = sum(
        (2 ** int(grades[i]) - 1) / math.log2(position + 2)
        for position, i in enumerate(order)
    )
    ideal = sorted((int(g) for g in grades), reverse=True)[: min(k, len(grades))]
    idcg = sum(
        (2**grade - 1) / math.log2(position + 2) for position, grade in enumerate(ideal)
    )
    return float(dcg / idcg) if idcg > 0 else 0.0


def evaluate_pairs(
    dataset: Dataset,
    score_fn: Callable[[str, str], float],
) -> dict[str, Any]:
    y: list[int] = []
    scores: list[float] = []
    rows: list[dict[str, Any]] = []
    for pair in dataset.pairs:
        demand_id = str(pair["demand_id"])
        achievement_id = str(pair["achievement_id"])
        grade = int(pair["relevance_grade"])
        score = float(score_fn(demand_id, achievement_id))
        y.append(1 if grade >= 1 else 0)
        scores.append(score)
        rows.append(
            {
                "pair_id": pair.get("pair_id"),
                "demand_id": demand_id,
                "achievement_id": achievement_id,
                "relevance_grade": grade,
                "pair_source": pair.get("pair_source"),
                "score": score,
            }
        )
    return {
        "n": len(y),
        "positives": int(sum(y)),
        "negatives": int(len(y) - sum(y)),
        "auc": safe_auc(y, scores),
        "accuracy_at_0_5": accuracy_at(y, scores, 0.5),
        "best_threshold": best_threshold(y, scores)[0],
        "best_threshold_accuracy": best_threshold(y, scores)[1],
        "rows": rows,
    }


def evaluate_queries(
    dataset: Dataset,
    score_fn: Callable[[str, str], float],
    k: int = 10,
) -> dict[str, Any]:
    query_demands = map_queries_to_demands(dataset.queries)
    rows: list[dict[str, Any]] = []
    ndcgs: list[float] = []
    skipped: list[str] = []
    for query in dataset.queries:
        query_id = str(query["query_id"])
        demand_id = query_demands.get(query_id)
        candidate_ids = [str(x) for x in (query.get("candidate_achievement_ids") or [])]
        grades_map = query.get("relevance_grades") or {}
        if not demand_id:
            skipped.append(query_id)
            continue
        grades = [int(grades_map.get(aid, 0)) for aid in candidate_ids]
        scores = [float(score_fn(demand_id, aid)) for aid in candidate_ids]
        value = ndcg_at_k(grades, scores, k=k)
        ndcgs.append(value)
        rows.append(
            {
                "query_id": query_id,
                "demand_id": demand_id,
                "n_candidates": len(candidate_ids),
                "n_relevant": int(sum(1 for g in grades if g >= 1)),
                "ndcg_at_10": value,
            }
        )
    return {
        "n_queries": len(ndcgs),
        "skipped": skipped,
        "mean_ndcg_at_10": float(np.mean(ndcgs)) if ndcgs else float("nan"),
        "std_ndcg_at_10": float(np.std(ndcgs)) if ndcgs else float("nan"),
        "rows": rows,
    }


def paired_bootstrap_auc_diff(
    y: list[int] | np.ndarray,
    scores_a: list[float] | np.ndarray,
    scores_b: list[float] | np.ndarray,
    n_boot: int = 2000,
    seed: int = 20261129,
) -> dict[str, float]:
    """Bootstrap 95% CI for AUC(a) - AUC(b)."""
    y = np.asarray(y, dtype=int)
    scores_a = np.asarray(scores_a, dtype=float)
    scores_b = np.asarray(scores_b, dtype=float)
    rng = np.random.default_rng(seed)
    diffs: list[float] = []
    for _ in range(n_boot):
        idx = rng.integers(0, len(y), len(y))
        yy = y[idx]
        if len(set(yy.tolist())) < 2:
            continue
        diff = safe_auc(yy, scores_a[idx]) - safe_auc(yy, scores_b[idx])
        if not math.isnan(diff):
            diffs.append(diff)
    if not diffs:
        return {
            "mean": float("nan"),
            "ci_low": float("nan"),
            "ci_high": float("nan"),
            "p_positive": float("nan"),
        }
    array = np.asarray(diffs, dtype=float)
    return {
        "mean": float(array.mean()),
        "ci_low": float(np.percentile(array, 2.5)),
        "ci_high": float(np.percentile(array, 97.5)),
        "p_positive": float((array > 0).mean()),
    }


def b2_score(dataset: Dataset) -> Callable[[str, str], float]:
    def score(demand_id: str, achievement_id: str) -> float:
        row = dataset.b2.get(pair_key(demand_id, achievement_id))
        return float(row["total_score"]) if row else 0.0

    return score


def grade_score(labels: dict[str, int]) -> Callable[[str, str], float]:
    def score(demand_id: str, achievement_id: str) -> float:
        return float(labels.get(pair_key(demand_id, achievement_id), 0))

    return score
