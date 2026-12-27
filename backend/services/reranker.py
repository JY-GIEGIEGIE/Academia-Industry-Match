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

    def _resolve_b2_map(
        self,
        matches: list[dict[str, Any]] | None,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, int]], dict[str, int]]:
        """Merge static B2 rows with live batch matches for rank computation."""
        live_by_key: dict[str, dict[str, Any]] = {}
        live_by_demand: dict[str, dict[str, dict[str, Any]]] = {}
        for match in matches or []:
            did = str(match.get("demand_id") or "")
            aid = str(match.get("achievement_id") or "")
            if not did or not aid:
                continue
            key = self.pair_key(did, aid)
            live_by_key[key] = match
            live_by_demand.setdefault(did, {})[aid] = match

        rank_by_demand: dict[str, dict[str, int]] = {}
        n_by_demand: dict[str, int] = {}
        for did, live_rows in live_by_demand.items():
            merged: dict[str, float] = {}
            for row in self.dataset.b2_by_demand.get(did, []):
                aid = str(row["achievement_id"])
                merged[aid] = float(row.get("total_score", 0.0))
            for aid, row in live_rows.items():
                merged[aid] = float(row.get("total_score", 0.0))
            ordered = sorted(merged.items(), key=lambda item: (-item[1], item[0]))
            rank_by_demand[did] = {
                aid: rank for rank, (aid, _) in enumerate(ordered)
            }
            n_by_demand[did] = max(1, len(ordered))
        return live_by_key, rank_by_demand, n_by_demand

    def _scores(
        self,
        pairs: list[tuple[str, str]],
        *,
        matches: list[dict[str, Any]] | None = None,
        inputs: dict[str, Any] | None = None,
    ) -> dict[int, float]:
        from scripts.training.reranker_data import (
            _achievement_text,
            _cosine,
            _demand_text,
        )

        # Build overlaid lookups when live DB inputs are provided.
        if inputs:
            live_demands = {
                str(d["demand_id"]): d
                for d in (inputs.get("demands") or [])
                if d.get("demand_id")
            }
            live_achievements = {
                str(aid): a for aid, a in (inputs.get("achievements") or {}).items()
            }
            live_labels = {
                str(aid): lbl for aid, lbl in (inputs.get("labels") or {}).items()
            }
            live_profiles = {
                str(aid): prof for aid, prof in (inputs.get("profiles") or {}).items()
            }
            live_ach_vectors = {
                str(aid): self.np.asarray(vec, dtype=self.np.float32)
                for aid, vec in (inputs.get("ach_vectors") or {}).items()
                if vec is not None and len(vec) > 0
            }
            live_demand_vectors = {
                str(did): self.np.asarray(vec, dtype=self.np.float32)
                for did, vec in (inputs.get("demand_vectors") or {}).items()
                if vec is not None and len(vec) > 0
            }
        else:
            live_demands = {}
            live_achievements = {}
            live_labels = {}
            live_profiles = {}
            live_ach_vectors = {}
            live_demand_vectors = {}

        merged_ach_vectors: dict[str, Any] | None = None
        sem_stats_cache: dict[str, tuple[dict[str, int], int, float, float]] = {}
        tfidf_cache: dict[str, tuple[dict[str, float], dict[str, int], int]] = {}
        live_b2_by_key, live_b2_rank, live_b2_n = self._resolve_b2_map(matches)

        def _get_merged_ach_vectors() -> dict[str, Any]:
            nonlocal merged_ach_vectors
            if merged_ach_vectors is None:
                merged_ach_vectors = dict(self.dataset.ach_vectors)
                merged_ach_vectors.update(live_ach_vectors)
            return merged_ach_vectors

        def _semantic_stats(demand_id: str) -> tuple[dict[str, int], int, float, float]:
            if demand_id not in sem_stats_cache:
                d_vec = live_demand_vectors.get(demand_id)
                if d_vec is None:
                    d_vec = self.dataset.demand_vectors.get(demand_id)
                pool = _get_merged_ach_vectors()
                if d_vec is None or not pool:
                    sem_stats_cache[demand_id] = ({}, max(1, len(pool)), 0.0, 0.0)
                else:
                    sc = {aid: _cosine(d_vec, avec) for aid, avec in pool.items()}
                    ordered = sorted(sc.items(), key=lambda item: (-item[1], item[0]))
                    ranks = {aid: rank for rank, (aid, _) in enumerate(ordered)}
                    vals = list(sc.values())
                    sem_stats_cache[demand_id] = (
                        ranks,
                        max(1, len(vals)),
                        float(self.np.mean(vals)),
                        float(self.np.std(vals)),
                    )
            return sem_stats_cache[demand_id]

        def _tfidf_stats(
            demand_id: str, demand: dict[str, Any]
        ) -> tuple[dict[str, float], dict[str, int], int]:
            if demand_id in tfidf_cache:
                return tfidf_cache[demand_id]
            vectorizer = getattr(self.dataset, "tfidf_vectorizer", None)
            base_matrix = getattr(self.dataset, "ach_tfidf", None)
            base_ids = tuple(getattr(self.dataset, "ach_tfidf_ids", ()) or ())
            if vectorizer is None or base_matrix is None or not base_ids:
                tfidf_cache[demand_id] = ({}, {}, 1)
                return tfidf_cache[demand_id]

            d_vec = vectorizer.transform([_demand_text(demand)])
            base_scores = (d_vec @ base_matrix.T).toarray()[0]
            scores_map = {
                aid: float(base_scores[pos]) for pos, aid in enumerate(base_ids)
            }
            # Transform only dynamic or text-edited achievements; static v0.1.2
            # rows reuse the precomputed matrix directly.
            extra_ids: list[str] = []
            extra_texts: list[str] = []
            for aid, ach in live_achievements.items():
                base_ach = self.dataset.achievements.get(aid)
                base_lbl = self.dataset.labels.get(aid)
                base_prof = self.dataset.profiles.get(aid) or {}
                lbl = live_labels.get(aid) or base_lbl or {}
                prof = live_profiles.get(aid) or base_prof
                if base_ach is None or (
                    str(ach.get("title_original") or "")
                    != str(base_ach.get("title_original") or "")
                    or str(ach.get("abstract_original") or "")
                    != str(base_ach.get("abstract_original") or "")
                    or str(prof.get("text") or "") != str(base_prof.get("text") or "")
                ):
                    extra_ids.append(aid)
                    extra_texts.append(_achievement_text(ach, lbl, prof))
            if extra_ids:
                extra_matrix = vectorizer.transform(extra_texts)
                extra_scores = (d_vec @ extra_matrix.T).toarray()[0]
                for pos, aid in enumerate(extra_ids):
                    scores_map[aid] = float(extra_scores[pos])

            ordered = sorted(scores_map.items(), key=lambda item: (-item[1], item[0]))
            ranks = {aid: rank for rank, (aid, _) in enumerate(ordered)}
            result = (scores_map, ranks, max(1, len(ordered)))
            tfidf_cache[demand_id] = result
            return result

        rows: list[list[float]] = []
        indexes: list[int] = []
        b2_totals: list[float] = []
        for index, (demand_id, achievement_id) in enumerate(pairs):
            key = self.pair_key(demand_id, achievement_id)
            use_static_fast_path = (
                inputs is None
                and demand_id in self.dataset.demands
                and achievement_id in self.dataset.achievements
                and key in self.dataset.b2
            )
            if use_static_fast_path:
                features = self.dataset.features(demand_id, achievement_id)
                b2_row = self.dataset.b2.get(key) or {}
                b2_totals.append(float(b2_row.get("total_score", 0.0)))
                rows.append([features[name] for name in self.features])
                indexes.append(index)
                continue

            demand = live_demands.get(demand_id) or self.dataset.demands.get(demand_id)
            achievement = live_achievements.get(
                achievement_id
            ) or self.dataset.achievements.get(achievement_id)
            if demand is None or achievement is None:
                continue

            label = (
                live_labels.get(achievement_id)
                or self.dataset.labels.get(achievement_id)
                or {"achievement_id": achievement_id, "tags": [], "extraction": {}}
            )
            profile = (
                live_profiles.get(achievement_id)
                or self.dataset.profiles.get(achievement_id)
                or {}
            )
            b2_row = live_b2_by_key.get(key) or self.dataset.b2_row(
                demand_id, achievement_id
            )
            if demand_id in live_b2_rank:
                b2_rank_val = live_b2_rank[demand_id].get(achievement_id, 999)
                n_b2_val = live_b2_n[demand_id]
            else:
                b2_rank_val = self.dataset.b2_rank.get(key, 999)
                n_b2_val = max(1, len(self.dataset.b2_by_demand.get(demand_id, [])))

            d_vec = live_demand_vectors.get(demand_id)
            if d_vec is None:
                d_vec = self.dataset.demand_vectors.get(demand_id)
            a_vec = live_ach_vectors.get(achievement_id)
            if a_vec is None:
                a_vec = self.dataset.ach_vectors.get(achievement_id)
            sem_cos = _cosine(d_vec, a_vec)
            sem_ranks, n_sem, sem_mean, sem_std = _semantic_stats(demand_id)
            sem_rank_val = sem_ranks.get(achievement_id, 999)

            tfidf_map, tfidf_ranks, n_tfidf_val = _tfidf_stats(demand_id, demand)
            tfidf_sim_val = tfidf_map.get(achievement_id, 0.0)
            tfidf_rank_val = tfidf_ranks.get(achievement_id, 999)

            features = self.dataset.dynamic_features(
                demand=demand,
                achievement=achievement,
                label=label,
                profile=profile,
                b2=b2_row,
                b2_rank=b2_rank_val,
                n_b2=n_b2_val,
                semantic_cosine=sem_cos,
                semantic_rank=sem_rank_val,
                n_semantic=n_sem,
                semantic_mean=sem_mean,
                semantic_std=sem_std,
                tfidf_sim=tfidf_sim_val,
                tfidf_rank=tfidf_rank_val,
                n_tfidf=n_tfidf_val,
            )
            b2_totals.append(float(b2_row.get("total_score", 0.0)) if b2_row else 0.0)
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
            b2_value = b2_totals[position] / 100.0
            score = (
                w_binary * binary[position]
                + w_regression * regression[position]
                + w_b2 * b2_value
            )
            scores[index] = max(0.0, min(1.0, float(score)))
        return scores

    def score_pairs(
        self,
        pairs: list[tuple[str, str]],
        *,
        matches: list[dict[str, Any]] | None = None,
        inputs: dict[str, Any] | None = None,
    ) -> dict[int, float]:
        """Public helper for the backfill script; returns index -> 0..1 score."""
        return self._scores(pairs, matches=matches, inputs=inputs)

    def rerank(
        self,
        matches: list[dict[str, Any]],
        *,
        inputs: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Attach reranker_score/model/version without touching B2/P1 fields."""
        pairs = [
            (
                str(match.get("demand_id")),
                str(match.get("achievement_id")),
            )
            for match in matches
        ]
        scores = self._scores(pairs, matches=matches, inputs=inputs)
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
    *,
    inputs: dict[str, Any] | None = None,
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
        runtime = _load_runtime()
        if inputs is not None:
            return runtime.rerank(matches, inputs=inputs), "s16-hybrid"
        return runtime.rerank(matches), "s16-hybrid"
    except Exception:
        logger.exception("S-16 reranker failed; falling back to B2")
        return matches, "fallback"
