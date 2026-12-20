"""Unit tests for S-22 feedback-driven reranker retraining helpers."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
for _extra in (str(ROOT), str(ROOT / "scripts" / "data")):
    if _extra not in sys.path:
        sys.path.insert(0, _extra)

from scripts.training import retrain_with_feedback as s22
from scripts.training.reranker_data import Dataset, pair_key


def _make_tiny_dataset() -> Dataset:
    demands = {
        "dem_001": {"demand_id": "dem_001", "tech_fields": ["cathode_material"]},
        "dem_002": {"demand_id": "dem_002", "tech_fields": ["electrolyte"]},
        "dem_003": {"demand_id": "dem_003", "tech_fields": ["separator"]},
    }
    achievements = {
        "ach_1": {"achievement_id": "ach_1", "type": "article"},
        "ach_2": {"achievement_id": "ach_2", "type": "review"},
        "ach_3": {"achievement_id": "ach_3", "type": "article"},
        "ach_frozen": {"achievement_id": "ach_frozen", "type": "article"},
        "ach_unmapped": {"achievement_id": "ach_unmapped", "type": "article"},
    }
    pairs = [
        {"demand_id": "dem_001", "achievement_id": "ach_frozen", "relevance_grade": 1},
    ]
    queries = [
        {
            "query_id": "q01",
            "notes": "需求 dem_002",
            "candidate_achievement_ids": ["ach_frozen"],
            "relevance_grades": {"ach_frozen": 1},
        },
        {
            "query_id": "q19",
            "notes": "cross-lingual query without demand anchor",
            "candidate_achievement_ids": ["ach_unmapped"],
            "relevance_grades": {"ach_unmapped": 1},
        },
    ]
    return Dataset(
        demands=demands,
        achievements=achievements,
        labels={aid: {"achievement_id": aid, "tags": [], "extraction": {}} for aid in achievements},
        profiles={},
        ach_vectors={},
        demand_vectors={},
        b2={},
        b2_by_demand={},
        b2_rank={},
        semantic_rank={},
        semantic_n={},
        semantic_mean={},
        semantic_std={},
        tfidf_sim={},
        tfidf_rank={},
        tfidf_n={},
        pairs=pairs,
        queries=queries,
        pair_test_keys={pair_key("dem_001", "ach_frozen")},
        query_pair_keys={pair_key("dem_002", "ach_frozen")},
    )


def test_build_strict_exclusion_covers_pairs_queries_and_unmapped():
    ds = _make_tiny_dataset()
    excl_pairs, unmapped_achs = s22.build_strict_exclusion(ds)
    assert pair_key("dem_001", "ach_frozen") in excl_pairs
    assert pair_key("dem_002", "ach_frozen") in excl_pairs
    assert unmapped_achs == {"ach_unmapped"}


def test_fuse_filters_frozen_unmapped_and_non_positive_intents():
    ds = _make_tiny_dataset()
    excl_pairs, unmapped_achs = s22.build_strict_exclusion(ds)
    weak = [
        {"demand_id": "dem_001", "achievement_id": "ach_1", "relevance_grade": 0},
        {"demand_id": "dem_001", "achievement_id": "ach_frozen", "relevance_grade": 1},
    ]
    feedbacks = [
        # Valid override of weak label.
        {
            "feedback_id": "fb_1",
            "demand_id": "dem_001",
            "achievement_id": "ach_1",
            "user_id": "u1",
            "rating": "useful",
            "reason_tags": [],
        },
        # Multi-user vote: irrelevant(0) + neutral(1) -> mean 0.5 -> half-up 1.
        {
            "feedback_id": "fb_2a",
            "demand_id": "dem_002",
            "achievement_id": "ach_2",
            "user_id": "u1",
            "rating": "irrelevant",
            "reason_tags": ["evidence_weak"],
        },
        {
            "feedback_id": "fb_2b",
            "demand_id": "dem_002",
            "achievement_id": "ach_2",
            "user_id": "u2",
            "rating": "neutral",
            "reason_tags": ["trl_gap"],
        },
        # Frozen pair -> must be excluded.
        {
            "feedback_id": "fb_excl",
            "demand_id": "dem_001",
            "achievement_id": "ach_frozen",
            "user_id": "u1",
            "rating": "useful",
            "reason_tags": [],
        },
        # Unmapped query candidate -> must be excluded.
        {
            "feedback_id": "fb_unmapped",
            "demand_id": "dem_003",
            "achievement_id": "ach_unmapped",
            "user_id": "u1",
            "rating": "irrelevant",
            "reason_tags": ["field_mismatch"],
        },
        # Unknown object -> skipped.
        {
            "feedback_id": "fb_unknown",
            "demand_id": "dem_999",
            "achievement_id": "ach_1",
            "user_id": "u1",
            "rating": "useful",
            "reason_tags": [],
        },
    ]
    intents = [
        # Boosts existing positive explicit feedback.
        {
            "intent_id": "int_1",
            "demand_id": "dem_001",
            "achievement_id": "ach_1",
            "status": "confirmed",
        },
        # Pure implicit positive intent.
        {
            "intent_id": "int_2",
            "demand_id": "dem_003",
            "achievement_id": "ach_3",
            "status": "expressed",
        },
        # Non-positive intents must be ignored.
        {
            "intent_id": "int_3",
            "demand_id": "dem_003",
            "achievement_id": "ach_1",
            "status": "declined",
        },
        {
            "intent_id": "int_4",
            "demand_id": "dem_003",
            "achievement_id": "ach_2",
            "status": "closed",
        },
    ]

    fused, weights, audit = s22.fuse_training_samples(
        weak_rows=weak,
        feedbacks=feedbacks,
        intents=intents,
        dataset=ds,
        excluded_pair_keys=excl_pairs,
        unmapped_query_ach_ids=unmapped_achs,
    )

    by_key = {pair_key(r["demand_id"], r["achievement_id"]): r for r in fused}
    assert len(fused) == 3
    assert len(weights) == 3
    assert pair_key("dem_001", "ach_frozen") not in by_key
    assert all(r["achievement_id"] != "ach_unmapped" for r in fused)

    # Weak label overridden by explicit useful feedback and boosted by confirmed intent.
    r1 = by_key[pair_key("dem_001", "ach_1")]
    assert r1["source"] == "feedback"
    assert r1["relevance_grade"] == 2
    assert r1["sample_weight"] == pytest.approx(6.0)

    # Multi-user irrelevant(0) + neutral(1) -> mean 0.5 -> half-up 1, weight avg (5+2.5)/2 = 3.75.
    r2 = by_key[pair_key("dem_002", "ach_2")]
    assert r2["source"] == "feedback"
    assert r2["relevance_grade"] == 1
    assert r2["sample_weight"] == pytest.approx(3.75)

    # Pure implicit expressed intent.
    r3 = by_key[pair_key("dem_003", "ach_3")]
    assert r3["source"] == "intent"
    assert r3["relevance_grade"] == 1
    assert r3["sample_weight"] == pytest.approx(2.0)

    assert audit["excluded_eval_overlaps"] == 2
    assert audit["ignored_non_positive_intents"] == 2
    assert audit["skipped_unknown_objects"] == 1
    assert audit["feedback_overrode_weak"] == 1
    assert audit["intent_boosted_feedback"] == 1
    assert audit["intent_added_new"] == 1
    assert audit["reason_tag_counts"] == {"evidence_weak": 1, "trl_gap": 1}


def test_fuse_rejects_invalid_rating():
    ds = _make_tiny_dataset()
    with pytest.raises(ValueError, match="Unsupported feedback rating"):
        s22.fuse_training_samples(
            weak_rows=[],
            feedbacks=[
                {
                    "feedback_id": "fb_bad",
                    "demand_id": "dem_001",
                    "achievement_id": "ach_1",
                    "user_id": "u1",
                    "rating": "invalid",
                }
            ],
            intents=[],
            dataset=ds,
            excluded_pair_keys=set(),
            unmapped_query_ach_ids=set(),
        )


def test_load_feedback_from_file(tmp_path: Path):
    snap = tmp_path / "snap.jsonl"
    lines = [
        json.dumps(
            {
                "record_type": "feedback",
                "feedback_id": "fb_1",
                "demand_id": "dem_001",
                "achievement_id": "ach_1",
                "user_id": "u1",
                "rating": "useful",
            }
        ),
        json.dumps(
            {
                "record_type": "intent",
                "intent_id": "int_1",
                "demand_id": "dem_001",
                "achievement_id": "ach_1",
                "initiator_user_id": "u1",
                "status": "confirmed",
            }
        ),
    ]
    snap.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    fbs, ints = s22.load_feedback_from_file(snap)
    assert len(fbs) == 1
    assert len(ints) == 1
    assert fbs[0]["rating"] == "useful"
    assert ints[0]["status"] == "confirmed"


def test_fit_weighted_models_smoke():
    rng = np.random.default_rng(42)
    X = pd.DataFrame(rng.normal(size=(40, 4)), columns=["f1", "f2", "f3", "f4"])
    y_bin = np.array([0] * 20 + [1] * 20, dtype=int)
    y_grade = np.array([0] * 20 + [2] * 20, dtype=float)
    weights = np.ones(40, dtype=float)
    weights[:4] = 5.0
    bin_models, reg_models = s22.fit_weighted_models(X, y_bin, y_grade, weights, [101, 102])
    assert len(bin_models) == 2
    assert len(reg_models) == 2
    probs = bin_models[0].predict_proba(X)[:, 1]
    assert probs.shape == (40,)


def test_seed_feedback_rejects_readonly_protected_db():
    """READONLY_PROTECTED_DBS blacklist guard fires before any DB connection."""
    protected_dsn = "postgresql://aim:ci-only@127.0.0.1:5432/s08_v012_20261123"
    with pytest.raises(RuntimeError, match="s08_v012_20261123"):
        s22.seed_feedback_to_db(protected_dsn, [], [], {})
