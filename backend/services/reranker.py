"""Optional S-16 hybrid reranker for the matching worker.

The reranker is disabled by default. When ``RERANKER_ENABLED=true`` and a
local model bundle exists, newly computed B2 matches are re-scored before P1
so the same reranked score is persisted once and served by both API sides.

Failure policy: any missing dependency, model file or feature error returns
the original B2 matches unchanged. The matching task must never fail because
the optional reranker is unavailable.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

RERANKER_MODEL_NAME = "s16-hybrid"
RERANKER_VERSION = "s16-hybrid-v1"
SUPPORTED_DATASET_VERSION = "v0.1.2"
_TRUTHY = {"1", "true", "yes", "on"}

_runtime: Any | None = None
_runtime_error: str | None = None


def reranker_enabled() -> bool:
    return os.getenv("RERANKER_ENABLED", "false").strip().lower() in _TRUTHY


def _model_path() -> Path:
    raw = os.getenv("RERANKER_MODEL_PATH", "").strip()
    if raw:
        return Path(raw)
    from scripts.training.reranker_data import DATA_DIR

    return DATA_DIR / "interim" / "s16_final_model.joblib"


def _data_dir() -> Path:
    raw = os.getenv("AIM_DATA_DIR", "").strip()
    if raw:
        return Path(raw)
    from scripts.training.reranker_data import DATA_DIR

    return DATA_DIR


def _resolve_version(model_path: Path) -> str:
    raw = os.getenv("RERANKER_VERSION", "").strip()
    if raw:
        return raw
    if "v2" in model_path.stem.lower():
        return "s16-hybrid-v2"
    return RERANKER_VERSION


def reranker_info() -> dict[str, Any]:
    """Small diagnostic payload for logs/tests; no model is loaded."""
    model_path = _model_path()
    return {
        "enabled": reranker_enabled(),
        "model": RERANKER_MODEL_NAME,
        "version": _resolve_version(model_path),
        "supported_dataset_version": SUPPORTED_DATASET_VERSION,
        "model_path": str(model_path),
        "model_exists": model_path.exists(),
    }


class HybridRerankerRuntime:
    """Loaded model + v0.1.2 feature context, cached once per worker process."""

    def __init__(self, data_dir: Path, model_path: Path) -> None:
        import joblib
        import numpy as np
        import pandas as pd
        from scripts.training.reranker_data import load_dataset, pair_key

        self.np = np
        self.pd = pd
        self.pair_key = pair_key
        self.dataset = load_dataset(data_dir)
        bundle = joblib.load(model_path)
        self.binary_models = list(bundle["binary_models"])
        self.regression_models = list(bundle["regression_models"])
        self.features = list(bundle["features"])
        self.weights = tuple(float(value) for value in bundle["weights"])
        self.version = str(bundle.get("version") or _resolve_version(model_path))
        if len(self.weights) != 3:
            raise ValueError("reranker weights must have three components")
        if not self.binary_models or not self.regression_models:
            raise ValueError("reranker model bundle is empty")

    def _scores(self, pairs: list[tuple[str, str]]) -> dict[int, float]:
        rows: list[list[float]] = []
        indexes: list[int] = []
        for index, (demand_id, achievement_id) in enumerate(pairs):
            if (
                demand_id not in self.dataset.demands
                or achievement_id not in self.dataset.achievements
            ):
                continue
            features = self.dataset.features(demand_id, achievement_id)
            rows.append([features[name] for name in self.features])
            indexes.append(index)
        if not rows:
            return {}

        frame = self.pd.DataFrame(rows, columns=self.features)
        binary = self.np.vstack(
            [model.predict_proba(frame)[:, 1] for model in self.binary_models]
        ).mean(axis=0)
        regression = self.np.vstack(
            [model.predict(frame) / 2.0 for model in self.regression_models]
        ).mean(axis=0)

        w_binary, w_regression, w_b2 = self.weights
        scores: dict[int, float] = {}
        for position, index in enumerate(indexes):
            demand_id, achievement_id = pairs[index]
            b2_row = self.dataset.b2.get(self.pair_key(demand_id, achievement_id)) or {}
            b2_value = float(b2_row.get("total_score", 0.0)) / 100.0
            score = (
                w_binary * binary[position]
                + w_regression * regression[position]
                + w_b2 * b2_value
            )
            scores[index] = max(0.0, min(1.0, float(score)))
        return scores

    def score_pairs(self, pairs: list[tuple[str, str]]) -> dict[int, float]:
        """Public helper for the backfill script; returns index -> 0..1 score."""
        return self._scores(pairs)

    def rerank(self, matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Attach reranker_score/model/version without touching B2/P1 fields."""
        pairs = [
            (
                str(match.get("demand_id")),
                str(match.get("achievement_id")),
            )
            for match in matches
        ]
        scores = self._scores(pairs)
        updated_matches: list[dict[str, Any]] = []
        for index, match in enumerate(matches):
            if index not in scores:
                updated_matches.append(match)
                continue
            updated = dict(match)
            updated["reranker_score"] = round(scores[index] * 100.0, 2)
            updated["reranker_model"] = RERANKER_MODEL_NAME
            updated["reranker_version"] = self.version
            updated_matches.append(updated)
        logger.info(
            "S-16 reranker scored %d/%d matches",
            len(scores),
            len(matches),
        )
        return updated_matches


def _load_runtime() -> HybridRerankerRuntime:
    global _runtime, _runtime_error

    if _runtime is not None:
        return _runtime
    if _runtime_error is not None:
        raise RuntimeError(_runtime_error)

    model_path = _model_path()
    if not model_path.exists():
        _runtime_error = f"S-16 reranker model not found: {model_path}"
        raise FileNotFoundError(_runtime_error)

    try:
        _runtime = HybridRerankerRuntime(_data_dir(), model_path)
    except Exception as exc:
        _runtime_error = f"S-16 reranker load failed: {exc}"
        raise
    logger.info("S-16 reranker loaded from %s", model_path)
    return _runtime


def reset_runtime() -> None:
    """Test/dev helper: force the model to be reloaded on the next task."""
    global _runtime, _runtime_error
    _runtime = None
    _runtime_error = None


def rerank_matches(
    matches: list[dict[str, Any]],
    version: str,
) -> tuple[list[dict[str, Any]], str]:
    """Optionally rerank B2 matches.

    Returns ``(matches, status)`` where status is one of ``disabled``,
    ``no-matches``, ``unsupported-version``, ``s16-hybrid`` or ``fallback``.
    """
    if not reranker_enabled():
        return matches, "disabled"
    if not matches:
        return matches, "no-matches"
    if version != SUPPORTED_DATASET_VERSION:
        logger.warning(
            "S-16 reranker skipped: dataset version %s is not %s",
            version,
            SUPPORTED_DATASET_VERSION,
        )
        return matches, "unsupported-version"

    try:
        return _load_runtime().rerank(matches), "s16-hybrid"
    except Exception:
        logger.exception("S-16 reranker failed; falling back to B2")
        return matches, "fallback"
