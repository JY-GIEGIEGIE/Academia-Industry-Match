#!/usr/bin/env python3
"""S-16 final hybrid reranker: binary + regression + B2 blend.

Weights are selected on the 20-query human ranking set (18 demand-anchored
queries); the frozen 50-pair set is only used for the final report and the
stability check. Training labels remain the LLM weak labels only.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier, LGBMRegressor
from sklearn.model_selection import GroupKFold

ROOT = Path(__file__).resolve().parents[2]
for extra in (str(ROOT), str(ROOT / "scripts" / "data")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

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
    grade_score,
    paired_bootstrap_auc_diff,
    safe_auc,
)
from scripts.training.train_reranker import (
    build_matrix,
    grouped_ndcg,
    load_weak_labels,
)

BASE_CONFIG = {
    "n_estimators": 300,
    "learning_rate": 0.05,
    "num_leaves": 31,
    "min_child_samples": 20,
    "subsample": 0.9,
    "colsample_bytree": 0.8,
    "reg_lambda": 1.0,
    "n_jobs": 4,
    "verbose": -1,
}


def task_pairs(dataset: Dataset) -> list[tuple[str, str]]:
    tasks: dict[str, tuple[str, str]] = {}
    for pair in dataset.pairs:
        demand_id = str(pair["demand_id"])
        achievement_id = str(pair["achievement_id"])
        tasks[pair_key(demand_id, achievement_id)] = (demand_id, achievement_id)
    query_demands = map_queries_to_demands(dataset.queries)
    for query in dataset.queries:
        demand_id = query_demands.get(str(query["query_id"]))
        if not demand_id:
            continue
        for achievement_id in query.get("candidate_achievement_ids") or []:
            achievement_id = str(achievement_id)
            tasks.setdefault(
                pair_key(demand_id, achievement_id),
                (demand_id, achievement_id),
            )
    return list(tasks.values())


def build_task_matrix(
    dataset: Dataset,
    tasks: list[tuple[str, str]],
    features: list[str],
) -> pd.DataFrame:
    rows = []
    for demand_id, achievement_id in tasks:
        feats = dataset.features(demand_id, achievement_id)
        rows.append([feats[name] for name in features])
    return pd.DataFrame(rows, columns=features)


def fit_models(
    X: pd.DataFrame,
    y_binary: np.ndarray,
    y_grade: np.ndarray,
    seeds: list[int],
) -> tuple[list[LGBMClassifier], list[LGBMRegressor]]:
    binary_models = []
    regression_models = []
    for seed in seeds:
        config = dict(BASE_CONFIG)
        config["random_state"] = seed
        binary = LGBMClassifier(objective="binary", **config)
        binary.fit(X, y_binary)
        binary_models.append(binary)
        regression = LGBMRegressor(objective="regression", **config)
        regression.fit(X, y_grade)
        regression_models.append(regression)
    return binary_models, regression_models


def component_scores(
    binary_models: list[LGBMClassifier],
    regression_models: list[LGBMRegressor],
    X_tasks: pd.DataFrame,
    tasks: list[tuple[str, str]],
    dataset: Dataset,
) -> dict[str, dict[str, Any]]:
    """Per-task binary/regression/B2 components, including per-seed values."""
    binary_matrix = np.vstack(
        [model.predict_proba(X_tasks)[:, 1] for model in binary_models]
    )
    regression_matrix = np.vstack(
        [model.predict(X_tasks) / 2.0 for model in regression_models]
    )
    result: dict[str, dict[str, Any]] = {}
    for index, (demand_id, achievement_id) in enumerate(tasks):
        b2 = dataset.b2.get(pair_key(demand_id, achievement_id))
        b2_value = float(b2["total_score"]) / 100.0 if b2 else 0.0
        result[pair_key(demand_id, achievement_id)] = {
            "binary": binary_matrix[:, index],
            "regression": regression_matrix[:, index],
            "b2": b2_value,
        }
    return result


def score_component(
    components: dict[str, dict[str, Any]],
    weights: tuple[float, float, float],
    seed: int | None = None,
) -> Callable[[str, str], float]:
    w_bin, w_reg, w_b2 = weights

    def score(demand_id: str, achievement_id: str) -> float:
        item = components[pair_key(demand_id, achievement_id)]
        if seed is None:
            binary = float(np.mean(item["binary"]))
            regression = float(np.mean(item["regression"]))
        else:
            binary = float(item["binary"][seed])
            regression = float(item["regression"][seed])
        return w_bin * binary + w_reg * regression + w_b2 * item["b2"]

    return score


def oof_components(
    dataset: Dataset,
    rows: list[dict[str, Any]],
    X: pd.DataFrame,
    y_binary: np.ndarray,
    y_grade: np.ndarray,
    groups: list[str],
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """5-fold OOF binary/regression/B2 components on weak labels."""
    splitter = GroupKFold(n_splits=5)
    oof_binary = np.zeros(len(y_binary), dtype=float)
    oof_regression = np.zeros(len(y_binary), dtype=float)
    for train_idx, val_idx in splitter.split(X, y_binary, groups):
        config = dict(BASE_CONFIG)
        binary = LGBMClassifier(objective="binary", **config)
        binary.fit(X.iloc[train_idx], y_binary[train_idx])
        oof_binary[val_idx] = binary.predict_proba(X.iloc[val_idx])[:, 1]
        regression = LGBMRegressor(objective="regression", **config)
        regression.fit(X.iloc[train_idx], y_grade[train_idx])
        oof_regression[val_idx] = regression.predict(X.iloc[val_idx]) / 2.0
    b2_values = np.asarray(
        [
            (
                float(
                    dataset.b2[pair_key(row["demand_id"], row["achievement_id"])][
                        "total_score"
                    ]
                )
                / 100.0
                if pair_key(row["demand_id"], row["achievement_id"]) in dataset.b2
                else 0.0
            )
            for row in rows
        ],
        dtype=float,
    )
    return oof_binary, oof_regression, b2_values


def query_pair_metrics(
    dataset: Dataset,
    score_fn: Callable[[str, str], float],
) -> dict[str, Any]:
    """Binary relevance AUC over the 360 demand-anchored query candidates."""
    query_demands = map_queries_to_demands(dataset.queries)
    y: list[int] = []
    scores: list[float] = []
    for query in dataset.queries:
        demand_id = query_demands.get(str(query["query_id"]))
        if not demand_id:
            continue
        grades = query.get("relevance_grades") or {}
        for achievement_id in query.get("candidate_achievement_ids") or []:
            aid = str(achievement_id)
            y.append(1 if int(grades.get(aid, 0)) >= 1 else 0)
            scores.append(float(score_fn(demand_id, aid)))
    return {
        "n": len(y),
        "positives": int(sum(y)),
        "auc": safe_auc(y, scores),
    }


def weight_grid(step: float = 0.1) -> list[tuple[float, float, float]]:
    values = [round(step * i, 4) for i in range(int(1 / step) + 1)]
    weights: list[tuple[float, float, float]] = []
    for w_b2 in values:
        for w_bin in values:
            w_reg = round(1.0 - w_b2 - w_bin, 4)
            if w_reg < -1e-9:
                continue
            weights.append((w_bin, max(0.0, w_reg), w_b2))
    return weights


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--labels", default=None)
    parser.add_argument("--seeds", type=int, default=10)
    parser.add_argument("--step", type=float, default=0.1)
    parser.add_argument(
        "--weights",
        default=None,
        help="bin,reg,b2; skip grid search and use these weights",
    )
    args = parser.parse_args()

    data_dir = Path(args.data_dir) if args.data_dir else DATA_DIR
    dataset = load_dataset(data_dir)
    rows = load_weak_labels(
        Path(args.labels)
        if args.labels
        else data_dir / "interim" / "s16_weak_labels_v0.1.2.jsonl"
    )
    X, y_binary, y_grade, groups = build_matrix(dataset, rows)
    features = list(X.columns)

    seeds = list(range(20261129, 20261129 + args.seeds))
    print(f"training binary+regression ensembles ({len(seeds)} seeds)")
    binary_models, regression_models = fit_models(X, y_binary, y_grade, seeds)

    tasks = task_pairs(dataset)
    X_tasks = build_task_matrix(dataset, tasks, features)
    components = component_scores(
        binary_models, regression_models, X_tasks, tasks, dataset
    )
    print(f"components cached for {len(tasks)} unique pairs")

    oof_binary, oof_regression, oof_b2 = oof_components(
        dataset, rows, X, y_binary, y_grade, groups
    )

    grid_results: list[dict[str, Any]] = []
    if args.weights:
        parts = tuple(float(value) for value in args.weights.split(","))
        if len(parts) != 3 or abs(sum(parts) - 1.0) > 1e-6:
            raise SystemExit("--weights must be three numbers summing to 1")
        best_weights = parts
        print(f"using fixed weights: {best_weights}")
    else:
        # Weight selection uses weak-label OOF and the 360 query candidate
        # pairs. The frozen 50 pairs are not part of selection.
        for weights in weight_grid(args.step):
            w_bin, w_reg, w_b2 = weights
            oof_score = w_bin * oof_binary + w_reg * oof_regression + w_b2 * oof_b2
            oof_auc = safe_auc(y_binary, oof_score)
            oof_ndcg = grouped_ndcg(groups, y_grade, oof_score)
            score_fn = score_component(components, weights)
            query_metrics = evaluate_queries(dataset, score_fn)
            query_pairs = query_pair_metrics(dataset, score_fn)
            grid_results.append(
                {
                    "weights": weights,
                    "oof_auc": oof_auc,
                    "oof_ndcg": oof_ndcg,
                    "query_ndcg": query_metrics["mean_ndcg_at_10"],
                    "query_pair_auc": query_pairs["auc"],
                    "dev_score": 0.5 * query_pairs["auc"]
                    + 0.5 * query_metrics["mean_ndcg_at_10"],
                }
            )
        grid_results.sort(
            key=lambda item: (
                item["dev_score"],
                item["query_pair_auc"],
            ),
            reverse=True,
        )
        best_weights = grid_results[0]["weights"]
        print("top dev weights (0.5*360-pair AUC + 0.5*query nDCG):")
        for item in grid_results[:10]:
            print(
                f"  bin={item['weights'][0]:.2f} "
                f"reg={item['weights'][1]:.2f} "
                f"b2={item['weights'][2]:.2f} "
                f"oof_auc={item['oof_auc']:.4f} "
                f"oof_ndcg={item['oof_ndcg']:.4f} "
                f"query_pair_auc={item['query_pair_auc']:.4f} "
                f"query_ndcg={item['query_ndcg']:.4f} "
                f"dev={item['dev_score']:.4f}"
            )

    best_score = score_component(components, best_weights)
    pairs = evaluate_pairs(dataset, best_score)
    queries = evaluate_queries(dataset, best_score)
    b2_pairs = evaluate_pairs(dataset, b2_score(dataset))
    b2_queries = evaluate_queries(dataset, b2_score(dataset))
    query_pairs = query_pair_metrics(dataset, best_score)
    b2_query_pairs = query_pair_metrics(dataset, b2_score(dataset))

    # Per-seed stability.
    seed_pair_aucs: list[float] = []
    seed_query_ndcgs: list[float] = []
    seed_pair_accs: list[float] = []
    for seed_index in range(len(seeds)):
        seed_fn = score_component(components, best_weights, seed=seed_index)
        seed_pair = evaluate_pairs(dataset, seed_fn)
        seed_query = evaluate_queries(dataset, seed_fn)
        seed_pair_aucs.append(seed_pair["auc"])
        seed_pair_accs.append(seed_pair["accuracy_at_0_5"])
        seed_query_ndcgs.append(seed_query["mean_ndcg_at_10"])

    pair_y = [1 if int(p["relevance_grade"]) >= 1 else 0 for p in dataset.pairs]
    pair_hybrid = [float(row["score"]) for row in pairs["rows"]]
    pair_b2 = [float(row["score"]) for row in b2_pairs["rows"]]
    bootstrap = paired_bootstrap_auc_diff(pair_y, pair_hybrid, pair_b2)

    # LLM baseline.
    llm_metrics = None
    eval_path = data_dir / "interim" / "s16_eval_labels_v0.1.2.jsonl"
    if eval_path.exists():
        grades: dict[str, int] = {}
        for line in eval_path.open(encoding="utf-8"):
            row = json.loads(line)
            if row.get("relevance_grade") is not None:
                grades[pair_key(row["demand_id"], row["achievement_id"])] = int(
                    row["relevance_grade"]
                )
        llm_metrics = {
            "pairs": evaluate_pairs(dataset, grade_score(grades)),
            "queries": evaluate_queries(dataset, grade_score(grades)),
            "n_labels": len(grades),
        }

    metrics = {
        "created_at": __import__("datetime")
        .datetime.now(__import__("datetime").timezone.utc)
        .isoformat(),
        "model": "hybrid_binary_regression_b2",
        "weights": {
            "binary": best_weights[0],
            "regression": best_weights[1],
            "b2": best_weights[2],
        },
        "dev_selection": grid_results[0] if grid_results else None,
        "seeds": seeds,
        "train_rows": len(rows),
        "features": features,
        "pairs": {k: v for k, v in pairs.items() if k != "rows"},
        "b2_pairs": {k: v for k, v in b2_pairs.items() if k != "rows"},
        "queries": queries,
        "b2_queries": b2_queries,
        "query_pairs": query_pairs,
        "b2_query_pairs": b2_query_pairs,
        "llm": llm_metrics,
        "bootstrap_auc_diff_hybrid_minus_b2": bootstrap,
        "seed_pair_aucs": seed_pair_aucs,
        "seed_pair_accs": seed_pair_accs,
        "seed_query_ndcgs": seed_query_ndcgs,
        "seed_pair_auc_mean": float(np.nanmean(seed_pair_aucs)),
        "seed_pair_auc_std": float(np.nanstd(seed_pair_aucs)),
        "seed_query_ndcg_mean": float(np.nanmean(seed_query_ndcgs)),
        "seed_query_ndcg_std": float(np.nanstd(seed_query_ndcgs)),
        "seed_positive_pair_auc": int(
            sum(1 for value in seed_pair_aucs if value > b2_pairs["auc"])
        ),
        "seed_positive_query_ndcg": int(
            sum(
                1 for value in seed_query_ndcgs if value > b2_queries["mean_ndcg_at_10"]
            )
        ),
    }

    output_dir = data_dir / "interim"
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "s16_final_metrics.json").write_text(
        json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    joblib.dump(
        {
            "binary_models": binary_models,
            "regression_models": regression_models,
            "features": features,
            "weights": best_weights,
        },
        output_dir / "s16_final_model.joblib",
    )

    print("\n=== FINAL HYBRID ===")
    print(
        f"weights: binary={best_weights[0]:.2f} "
        f"regression={best_weights[1]:.2f} b2={best_weights[2]:.2f}"
    )
    print(
        f"50 pairs: AUC={pairs['auc']:.4f} "
        f"acc@0.5={pairs['accuracy_at_0_5']:.4f} "
        f"(B2 AUC={b2_pairs['auc']:.4f} "
        f"acc={b2_pairs['accuracy_at_0_5']:.4f})"
    )
    print(
        f"query nDCG@10={queries['mean_ndcg_at_10']:.4f} "
        f"(B2={b2_queries['mean_ndcg_at_10']:.4f}, "
        f"n={queries['n_queries']})"
    )
    print(
        f"360 query pairs: AUC={query_pairs['auc']:.4f} "
        f"(B2={b2_query_pairs['auc']:.4f}, "
        f"n={query_pairs['n']})"
    )
    print(
        f"bootstrap AUC diff={bootstrap['mean']:.4f} "
        f"[{bootstrap['ci_low']:.4f}, {bootstrap['ci_high']:.4f}] "
        f"p_positive={bootstrap['p_positive']:.3f}"
    )
    print(
        f"seed stability: pair AUC {metrics['seed_pair_auc_mean']:.4f} "
        f"± {metrics['seed_pair_auc_std']:.4f} "
        f"({metrics['seed_positive_pair_auc']}/{len(seeds)} > B2); "
        f"query nDCG {metrics['seed_query_ndcg_mean']:.4f} "
        f"± {metrics['seed_query_ndcg_std']:.4f} "
        f"({metrics['seed_positive_query_ndcg']}/{len(seeds)} > B2)"
    )
    if llm_metrics:
        print(
            f"LLM: pair AUC={llm_metrics['pairs']['auc']:.4f} "
            f"query nDCG={llm_metrics['queries']['mean_ndcg_at_10']:.4f}"
        )
    print(f"saved {output_dir / 's16_final_metrics.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
