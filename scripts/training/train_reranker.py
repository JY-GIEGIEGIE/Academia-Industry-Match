#!/usr/bin/env python3
"""S-16 weak-supervised reranker training and frozen-set evaluation.

Protocol
--------
- Training: LLM weak labels from ``s16_weak_labels_v0.1.2.jsonl`` only.
- Model selection: 5-fold GroupKFold by demand on weak labels.
- Frozen test: 50 human pair labels; never used for training/tuning.
- Ranking diagnostic: 20 query candidate lists (18 map to a demand); these are
  human-labelled and are reported as an auxiliary ranking set, not as the
  frozen 50-pair test.

The reranker is a LightGBM binary classifier over deterministic features; the
final score is the mean predicted probability of a 10-seed ensemble.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier
from sklearn.model_selection import GroupKFold

ROOT = Path(__file__).resolve().parents[2]
for extra in (str(ROOT), str(ROOT / "scripts" / "data")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from scripts.training.reranker_data import (
    DATA_DIR,
    Dataset,
    load_dataset,
    pair_key,
)
from scripts.training.reranker_eval import (
    accuracy_at,
    b2_score,
    best_threshold,
    evaluate_pairs,
    evaluate_queries,
    grade_score,
    ndcg_at_k,
    paired_bootstrap_auc_diff,
    safe_auc,
)

DEFAULT_CONFIGS: list[dict[str, Any]] = [
    {"num_leaves": 7, "n_estimators": 300, "learning_rate": 0.05},
    {"num_leaves": 15, "n_estimators": 300, "learning_rate": 0.05},
    {"num_leaves": 31, "n_estimators": 300, "learning_rate": 0.05},
    {"num_leaves": 15, "n_estimators": 500, "learning_rate": 0.03},
    {"num_leaves": 15, "n_estimators": 250, "learning_rate": 0.08},
    {"num_leaves": 31, "n_estimators": 500, "learning_rate": 0.03},
    {"num_leaves": 7, "n_estimators": 500, "learning_rate": 0.03},
    {"num_leaves": 15, "n_estimators": 200, "learning_rate": 0.1},
]


def _now() -> str:
    return datetime.now(UTC).isoformat()


def load_weak_labels(path: Path) -> list[dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    with path.open("r", encoding="utf-8") as fh:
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
            latest[key] = row
    return list(latest.values())


def build_matrix(
    dataset: Dataset,
    rows: list[dict[str, Any]],
) -> tuple[pd.DataFrame, np.ndarray, np.ndarray, list[str]]:
    feature_names: list[str] | None = None
    matrix: list[dict[str, float]] = []
    y_binary: list[int] = []
    y_grade: list[int] = []
    groups: list[str] = []
    for row in rows:
        demand_id = str(row["demand_id"])
        achievement_id = str(row["achievement_id"])
        feats = dataset.features(demand_id, achievement_id)
        if feature_names is None:
            feature_names = sorted(feats)
        matrix.append(feats)
        grade = int(row["relevance_grade"])
        y_binary.append(1 if grade >= 1 else 0)
        y_grade.append(grade)
        groups.append(demand_id)
    if feature_names is None:
        raise SystemExit("no training rows")
    X = pd.DataFrame(matrix, columns=feature_names)
    return X, np.asarray(y_binary), np.asarray(y_grade), groups


def grouped_ndcg(
    groups: list[str],
    grades: np.ndarray,
    scores: np.ndarray,
    k: int = 10,
) -> float:
    grouped: dict[str, list[tuple[int, float]]] = {}
    for group, grade, score in zip(groups, grades, scores):
        grouped.setdefault(str(group), []).append((int(grade), float(score)))
    values: list[float] = []
    for items in grouped.values():
        if len(items) < 2:
            continue
        if not any(grade >= 1 for grade, _ in items):
            continue
        values.append(
            ndcg_at_k(
                [grade for grade, _ in items],
                [score for _, score in items],
                k=k,
            )
        )
    return float(np.mean(values)) if values else float("nan")


def base_config(config: dict[str, Any], seed: int) -> dict[str, Any]:
    return {
        "objective": "binary",
        "n_estimators": 300,
        "learning_rate": 0.05,
        "num_leaves": 15,
        "min_child_samples": 20,
        "subsample": 0.9,
        "colsample_bytree": 0.8,
        "reg_lambda": 1.0,
        "random_state": seed,
        "n_jobs": 4,
        "verbose": -1,
        **config,
    }


def cross_validate(
    X: pd.DataFrame,
    y: np.ndarray,
    grades: np.ndarray,
    groups: list[str],
    config: dict[str, Any],
    seed: int = 20261129,
) -> dict[str, Any]:
    n_splits = min(5, len(set(groups)))
    splitter = GroupKFold(n_splits=n_splits)
    aucs: list[float] = []
    accs: list[float] = []
    ndcgs: list[float] = []
    oof = np.zeros(len(y), dtype=float)
    for train_idx, val_idx in splitter.split(X, y, groups):
        model = LGBMClassifier(**base_config(config, seed))
        model.fit(X.iloc[train_idx], y[train_idx])
        probs = model.predict_proba(X.iloc[val_idx])[:, 1]
        oof[val_idx] = probs
        aucs.append(safe_auc(y[val_idx], probs))
        accs.append(accuracy_at(y[val_idx], probs, 0.5))
        ndcgs.append(
            grouped_ndcg(
                [groups[i] for i in val_idx],
                grades[val_idx],
                probs,
            )
        )
    threshold, threshold_acc = best_threshold(y, oof)
    return {
        "config": config,
        "cv_auc_mean": float(np.nanmean(aucs)),
        "cv_auc_std": float(np.nanstd(aucs)),
        "cv_accuracy_0_5_mean": float(np.nanmean(accs)),
        "cv_ndcg_mean": float(np.nanmean(ndcgs)),
        "cv_ndcg_std": float(np.nanstd(ndcgs)),
        "oof_auc": safe_auc(y, oof),
        "oof_best_threshold": threshold,
        "oof_best_threshold_accuracy": threshold_acc,
        "oof": oof,
    }


def train_ensemble(
    X: pd.DataFrame,
    y: np.ndarray,
    config: dict[str, Any],
    seeds: list[int],
) -> tuple[list[LGBMClassifier], np.ndarray]:
    models: list[LGBMClassifier] = []
    importances: list[np.ndarray] = []
    for seed in seeds:
        model = LGBMClassifier(**base_config(config, seed))
        model.fit(X, y)
        models.append(model)
        importances.append(model.feature_importances_.astype(float))
    return models, np.mean(importances, axis=0)


def score_ensemble(
    dataset: Dataset,
    models: list[LGBMClassifier],
    feature_names: list[str],
    demand_id: str,
    achievement_id: str,
) -> float:
    feats = dataset.features(demand_id, achievement_id)
    frame = pd.DataFrame(
        [[feats[name] for name in feature_names]], columns=feature_names
    )
    probs = [float(model.predict_proba(frame)[0, 1]) for model in models]
    return float(np.mean(probs))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--labels", default=None)
    parser.add_argument("--eval-labels", default=None)
    parser.add_argument("--seeds", type=int, default=10)
    parser.add_argument("--output-dir", default=None)
    args = parser.parse_args()

    data_dir = Path(args.data_dir) if args.data_dir else DATA_DIR
    dataset = load_dataset(data_dir)
    labels_path = Path(
        args.labels or data_dir / "interim" / "s16_weak_labels_v0.1.2.jsonl"
    )
    rows = load_weak_labels(labels_path)
    if len(rows) < 100:
        raise SystemExit(f"too few weak labels: {len(rows)}")

    X, y, grades, groups = build_matrix(dataset, rows)
    feature_names = list(X.columns)
    print(
        f"train rows={len(rows)} features={len(feature_names)} "
        f"positives={int(y.sum())} negatives={int(len(y) - y.sum())} "
        f"demands={len(set(groups))}"
    )

    results: list[dict[str, Any]] = []
    for config in DEFAULT_CONFIGS:
        cv = cross_validate(X, y, grades, groups, config)
        results.append(cv)
        print(
            f"config={config} cv_auc={cv['cv_auc_mean']:.4f} "
            f"cv_acc={cv['cv_accuracy_0_5_mean']:.4f} "
            f"cv_ndcg={cv['cv_ndcg_mean']:.4f}"
        )
    best = max(
        results,
        key=lambda item: (
            item["cv_auc_mean"],
            item["cv_ndcg_mean"],
        ),
    )
    print(f"best config={best['config']}")

    seeds = list(range(20261129, 20261129 + args.seeds))
    models, importance = train_ensemble(X, y, best["config"], seeds)

    def reranker_score(demand_id: str, achievement_id: str) -> float:
        return score_ensemble(dataset, models, feature_names, demand_id, achievement_id)

    pairs = evaluate_pairs(dataset, reranker_score)
    queries = evaluate_queries(dataset, reranker_score)
    b2_pairs = evaluate_pairs(dataset, b2_score(dataset))
    b2_queries = evaluate_queries(dataset, b2_score(dataset))

    # Per-seed predictions for stability reporting.
    seed_pair_aucs: list[float] = []
    seed_query_ndcgs: list[float] = []
    for model in models:

        def one_seed(demand_id: str, achievement_id: str, model=model) -> float:
            feats = dataset.features(demand_id, achievement_id)
            frame = pd.DataFrame(
                [[feats[name] for name in feature_names]],
                columns=feature_names,
            )
            return float(model.predict_proba(frame)[0, 1])

        seed_pair_aucs.append(evaluate_pairs(dataset, one_seed)["auc"])
        seed_query_ndcgs.append(evaluate_queries(dataset, one_seed)["mean_ndcg_at_10"])

    # Optional LLM baseline on the frozen pair/query sets.
    llm_metrics: dict[str, Any] | None = None
    eval_labels_path = Path(
        args.eval_labels or data_dir / "interim" / "s16_eval_labels_v0.1.2.jsonl"
    )
    if eval_labels_path.exists():
        grades_map: dict[str, int] = {}
        with eval_labels_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                row = json.loads(line)
                if row.get("relevance_grade") is None:
                    continue
                grades_map[
                    pair_key(str(row["demand_id"]), str(row["achievement_id"]))
                ] = int(row["relevance_grade"])
        llm_metrics = {
            "pairs": evaluate_pairs(dataset, grade_score(grades_map)),
            "queries": evaluate_queries(dataset, grade_score(grades_map)),
            "n_labels": len(grades_map),
        }

    pair_y = [1 if int(p["relevance_grade"]) >= 1 else 0 for p in dataset.pairs]
    pair_reranker = [float(row["score"]) for row in pairs["rows"]]
    pair_b2 = [float(row["score"]) for row in b2_pairs["rows"]]
    bootstrap = paired_bootstrap_auc_diff(pair_y, pair_reranker, pair_b2)

    metrics = {
        "created_at": _now(),
        "train_rows": len(rows),
        "features": feature_names,
        "best_config": best["config"],
        "cv": {
            key: value for key, value in best.items() if key not in {"config", "oof"}
        },
        "pairs": {key: value for key, value in pairs.items() if key != "rows"},
        "b2_pairs": {key: value for key, value in b2_pairs.items() if key != "rows"},
        "queries": queries,
        "b2_queries": b2_queries,
        "llm": (
            {
                "pairs": llm_metrics["pairs"],
                "queries": llm_metrics["queries"],
                "n_labels": llm_metrics["n_labels"],
            }
            if llm_metrics
            else None
        ),
        "bootstrap_auc_diff_reranker_minus_b2": bootstrap,
        "seed_pair_aucs": seed_pair_aucs,
        "seed_query_ndcgs": seed_query_ndcgs,
        "seed_pair_auc_mean": float(np.nanmean(seed_pair_aucs)),
        "seed_pair_auc_std": float(np.nanstd(seed_pair_aucs)),
        "seed_query_ndcg_mean": float(np.nanmean(seed_query_ndcgs)),
        "seed_query_ndcg_std": float(np.nanstd(seed_query_ndcgs)),
    }

    output_dir = Path(args.output_dir or data_dir / "interim")
    output_dir.mkdir(parents=True, exist_ok=True)
    metrics_path = output_dir / "s16_metrics.json"
    metrics_path.write_text(
        json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    pd.DataFrame(
        [{**row, "method": "reranker"} for row in pairs["rows"]]
        + [{**row, "method": "b2"} for row in b2_pairs["rows"]]
    ).to_csv(output_dir / "s16_test_predictions.csv", index=False)

    pd.DataFrame(
        {
            "feature": feature_names,
            "importance": importance,
        }
    ).sort_values("importance", ascending=False).to_csv(
        output_dir / "s16_feature_importance.csv", index=False
    )

    query_rows: list[dict[str, Any]] = []
    for method, query_metrics in [
        ("reranker", queries),
        ("b2", b2_queries),
        (
            "llm",
            llm_metrics["queries"] if llm_metrics else None,
        ),
    ]:
        if not query_metrics:
            continue
        for row in query_metrics["rows"]:
            query_rows.append({**row, "method": method})
    pd.DataFrame(query_rows).to_csv(
        output_dir / "s16_query_predictions.csv", index=False
    )

    import joblib

    joblib.dump(
        {
            "models": models,
            "features": feature_names,
            "config": best["config"],
            "seeds": seeds,
        },
        output_dir / "s16_models.joblib",
    )

    print("\n=== FROZEN 50 PAIRS ===")
    for name, value in [
        ("B2", b2_pairs),
        ("Reranker", pairs),
        ("LLM", llm_metrics["pairs"] if llm_metrics else None),
    ]:
        if value is None:
            continue
        print(
            f"{name:10s} AUC={value['auc']:.4f} "
            f"acc@0.5={value['accuracy_at_0_5']:.4f} "
            f"best_acc={value['best_threshold_accuracy']:.4f}"
        )
    print(
        f"bootstrap AUC diff (reranker-B2): "
        f"{bootstrap['mean']:.4f} "
        f"[{bootstrap['ci_low']:.4f}, {bootstrap['ci_high']:.4f}] "
        f"p_positive={bootstrap['p_positive']:.3f}"
    )
    print("\n=== QUERY nDCG@10 ===")
    print(f"B2       {b2_queries['mean_ndcg_at_10']:.4f} (n={b2_queries['n_queries']})")
    print(f"Reranker {queries['mean_ndcg_at_10']:.4f} (n={queries['n_queries']})")
    if llm_metrics:
        print(
            f"LLM      {llm_metrics['queries']['mean_ndcg_at_10']:.4f} "
            f"(n={llm_metrics['queries']['n_queries']})"
        )
    print(
        f"seed pair AUC {metrics['seed_pair_auc_mean']:.4f} "
        f"± {metrics['seed_pair_auc_std']:.4f}; "
        f"seed nDCG {metrics['seed_query_ndcg_mean']:.4f} "
        f"± {metrics['seed_query_ndcg_std']:.4f}"
    )
    print(f"saved {metrics_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
