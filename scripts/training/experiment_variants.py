#!/usr/bin/env python3
"""Compare binary / regression / LambdaRank rerankers and B2 blends.

This is an experiment driver, not the final production script. It keeps the
same GroupKFold split and frozen 50-pair test so variants are comparable.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier, LGBMRanker, LGBMRegressor
from sklearn.model_selection import GroupKFold

ROOT = Path(__file__).resolve().parents[2]
for extra in (str(ROOT), str(ROOT / "scripts" / "data")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from scripts.training.reranker_data import DATA_DIR, load_dataset, pair_key
from scripts.training.reranker_eval import (
    b2_score,
    evaluate_pairs,
    evaluate_queries,
    grade_score,
    safe_auc,
)
from scripts.training.train_reranker import (
    build_matrix,
    grouped_ndcg,
    load_weak_labels,
)

CONFIG = {
    "n_estimators": 300,
    "learning_rate": 0.05,
    "num_leaves": 31,
    "min_child_samples": 20,
    "subsample": 0.9,
    "colsample_bytree": 0.8,
    "reg_lambda": 1.0,
    "random_state": 20261129,
    "n_jobs": 4,
    "verbose": -1,
}


def make_model(kind: str):
    if kind == "binary":
        return LGBMClassifier(objective="binary", **CONFIG)
    if kind == "regression":
        return LGBMRegressor(objective="regression", **CONFIG)
    if kind == "ranker":
        return LGBMRanker(
            objective="lambdarank",
            label_gain=[0, 1, 3],
            lambdarank_truncation_level=10,
            **CONFIG,
        )
    raise ValueError(kind)


def fit_model(model, kind: str, X: pd.DataFrame, y: np.ndarray, groups: list[str]):
    if kind == "ranker":
        order = np.argsort(np.asarray(groups), kind="stable")
        X_sorted = X.iloc[order]
        y_sorted = y[order]
        sorted_groups = np.asarray(groups)[order]
        _, group_sizes = np.unique(sorted_groups, return_counts=True)
        model.fit(X_sorted, y_sorted, group=group_sizes)
    else:
        model.fit(X, y)
    return model


def predict_model(model, kind: str, X: pd.DataFrame) -> np.ndarray:
    if kind in ("ranker", "regression"):
        return np.asarray(model.predict(X), dtype=float)
    return np.asarray(model.predict_proba(X)[:, 1], dtype=float)


def cross_validate_kind(
    kind: str,
    X: pd.DataFrame,
    y_binary: np.ndarray,
    y_grade: np.ndarray,
    groups: list[str],
) -> dict[str, Any]:
    splitter = GroupKFold(n_splits=5)
    aucs: list[float] = []
    ndcgs: list[float] = []
    for train_idx, val_idx in splitter.split(X, y_binary, groups):
        model = make_model(kind)
        train_y = y_binary[train_idx] if kind == "binary" else y_grade[train_idx]
        fit_model(
            model,
            kind,
            X.iloc[train_idx],
            train_y,
            [groups[i] for i in train_idx],
        )
        scores = predict_model(model, kind, X.iloc[val_idx])
        aucs.append(safe_auc(y_binary[val_idx], scores))
        ndcgs.append(
            grouped_ndcg(
                [groups[i] for i in val_idx],
                y_grade[val_idx],
                scores,
            )
        )
    return {
        "kind": kind,
        "cv_auc_mean": float(np.nanmean(aucs)),
        "cv_auc_std": float(np.nanstd(aucs)),
        "cv_ndcg_mean": float(np.nanmean(ndcgs)),
        "cv_ndcg_std": float(np.nanstd(ndcgs)),
    }


def fit_full(kind: str, X, y_binary, y_grade, groups, seeds: list[int]):
    models = []
    train_y = y_binary if kind == "binary" else y_grade
    for seed in seeds:
        config = dict(CONFIG)
        config["random_state"] = seed
        if kind == "binary":
            model = LGBMClassifier(objective="binary", **config)
        elif kind == "regression":
            model = LGBMRegressor(objective="regression", **config)
        else:
            model = LGBMRanker(
                objective="lambdarank",
                label_gain=[0, 1, 3],
                lambdarank_truncation_level=10,
                **config,
            )
        fit_model(model, kind, X, train_y, groups)
        models.append(model)
    return models


def ensemble_score(dataset, models, kind, features, demand_id, achievement_id):
    feats = dataset.features(demand_id, achievement_id)
    frame = pd.DataFrame([[feats[name] for name in features]], columns=features)
    values = [predict_model(model, kind, frame)[0] for model in models]
    return float(np.mean(values))


def blend_score(model_score: float, b2_value: float, alpha: float) -> float:
    # Binary/regression scores are normalised to roughly 0-1.
    return alpha * model_score + (1.0 - alpha) * (b2_value / 100.0)


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--labels", default=None)
    parser.add_argument("--seeds", type=int, default=5)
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

    results: list[dict[str, Any]] = []
    for kind in ("binary", "regression", "ranker"):
        cv = cross_validate_kind(kind, X, y_binary, y_grade, groups)
        print(
            kind, "CV", {k: round(v, 4) for k, v in cv.items() if isinstance(v, float)}
        )
        models = fit_full(
            kind,
            X,
            y_binary,
            y_grade,
            groups,
            list(range(20261129, 20261129 + args.seeds)),
        )

        def model_only(d, a, models=models, kind=kind):
            return ensemble_score(dataset, models, kind, features, d, a)

        def normalised(d, a, models=models, kind=kind):
            # Normalise regression/ranker scales to roughly 0-1.
            value = model_only(d, a)
            if kind == "regression":
                value = value / 2.0
            elif kind == "ranker":
                value = 1.0 / (1.0 + np.exp(-value))
            return float(value)

        pairs = evaluate_pairs(dataset, normalised)
        queries = evaluate_queries(dataset, normalised)
        blend_results = {}
        if kind in ("binary", "regression"):
            for alpha in (0.25, 0.5, 0.75):

                def blended(d, a, alpha=alpha, normalised=normalised):
                    b2 = dataset.b2.get(pair_key(d, a))
                    b2_value = float(b2["total_score"]) if b2 else 0.0
                    return blend_score(normalised(d, a), b2_value, alpha)

                blend_results[str(alpha)] = {
                    "pairs": evaluate_pairs(dataset, blended)["auc"],
                    "ndcg": evaluate_queries(dataset, blended)["mean_ndcg_at_10"],
                }
        result = {
            **cv,
            "pairs_auc": pairs["auc"],
            "pairs_acc": pairs["accuracy_at_0_5"],
            "query_ndcg": queries["mean_ndcg_at_10"],
            "blends": blend_results,
        }
        results.append(result)
        print(
            f"  test pairs_auc={pairs['auc']:.4f} "
            f"query_ndcg={queries['mean_ndcg_at_10']:.4f} "
            f"blends={ {k: {kk: round(vv, 4) for kk, vv in v.items()} for k, v in blend_results.items()} }"
        )

    # B2 and LLM references.
    b2_pairs = evaluate_pairs(dataset, b2_score(dataset))
    b2_queries = evaluate_queries(dataset, b2_score(dataset))
    print(
        f"B2 test pairs_auc={b2_pairs['auc']:.4f} "
        f"query_ndcg={b2_queries['mean_ndcg_at_10']:.4f}"
    )
    eval_path = data_dir / "interim" / "s16_eval_labels_v0.1.2.jsonl"
    if eval_path.exists():
        grades = {}
        for line in eval_path.open(encoding="utf-8"):
            row = json.loads(line)
            if row.get("relevance_grade") is not None:
                grades[pair_key(row["demand_id"], row["achievement_id"])] = int(
                    row["relevance_grade"]
                )
        llm_pairs = evaluate_pairs(dataset, grade_score(grades))
        llm_queries = evaluate_queries(dataset, grade_score(grades))
        print(
            f"LLM test pairs_auc={llm_pairs['auc']:.4f} "
            f"query_ndcg={llm_queries['mean_ndcg_at_10']:.4f}"
        )

    out = data_dir / "interim" / "s16_variants.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print("saved", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
