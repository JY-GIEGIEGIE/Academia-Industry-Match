"""Tests for the optional S-16 reranker integration (no model required)."""

from __future__ import annotations

from unittest import mock

import pytest
from backend.services import reranker
from backend.tasks import _run_match


class FakeRuntime:
    def rerank(self, matches):
        updated = []
        for match in matches:
            item = dict(match)
            item["reranker_score"] = round(float(match["total_score"]) / 2, 2)
            item["reranker_model"] = reranker.RERANKER_MODEL_NAME
            item["reranker_version"] = reranker.RERANKER_VERSION
            updated.append(item)
        return updated


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
def test_reranker_enabled_parsing(monkeypatch, value):
    monkeypatch.setenv("RERANKER_ENABLED", value)
    assert reranker.reranker_enabled() is True


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off"])
def test_reranker_disabled_parsing(monkeypatch, value):
    monkeypatch.setenv("RERANKER_ENABLED", value)
    assert reranker.reranker_enabled() is False


def test_disabled_returns_original_matches(monkeypatch):
    monkeypatch.setenv("RERANKER_ENABLED", "false")
    matches = [{"match_id": "m1", "total_score": 80.0}]
    updated, status = reranker.rerank_matches(matches, "v0.1.2")
    assert status == "disabled"
    assert updated is matches


def test_applied_reranker_adds_dual_score(monkeypatch):
    monkeypatch.setenv("RERANKER_ENABLED", "true")
    monkeypatch.setattr(reranker, "_load_runtime", lambda: FakeRuntime())
    matches = [
        {
            "match_id": "m1",
            "demand_id": "dem_005",
            "achievement_id": "ach_openalex_W4200428349",
            "total_score": 80.0,
            "reason": "b2 reason",
        }
    ]
    updated, status = reranker.rerank_matches(matches, "v0.1.2")
    assert status == "s16-hybrid"
    assert updated[0]["total_score"] == 80.0
    assert updated[0]["reranker_score"] == 40.0
    assert updated[0]["reranker_model"] == "s16-hybrid"
    assert updated[0]["reranker_version"] == "s16-hybrid-v1"
    assert updated[0]["reason"] == "b2 reason"
    assert matches[0]["total_score"] == 80.0


def test_runtime_failure_falls_back_to_b2(monkeypatch):
    monkeypatch.setenv("RERANKER_ENABLED", "true")

    def fail():
        raise FileNotFoundError("model missing")

    monkeypatch.setattr(reranker, "_load_runtime", fail)
    matches = [{"match_id": "m1", "total_score": 80.0}]
    updated, status = reranker.rerank_matches(matches, "v0.1.2")
    assert status == "fallback"
    assert updated is matches


def test_unsupported_version_skips_reranker(monkeypatch):
    monkeypatch.setenv("RERANKER_ENABLED", "true")
    monkeypatch.setattr(
        reranker,
        "_load_runtime",
        lambda: (_ for _ in ()).throw(AssertionError("must not load")),
    )
    matches = [{"match_id": "m1", "total_score": 80.0}]
    updated, status = reranker.rerank_matches(matches, "v0.0-old")
    assert status == "unsupported-version"
    assert updated is matches


def test_no_matches_skips_reranker(monkeypatch):
    monkeypatch.setenv("RERANKER_ENABLED", "true")
    updated, status = reranker.rerank_matches([], "v0.1.2")
    assert status == "no-matches"
    assert updated == []


def test_run_match_persists_dual_scores(monkeypatch):
    monkeypatch.setenv("RERANKER_ENABLED", "true")
    matches = [
        {
            "match_id": "match_dem_001_ach_001",
            "demand_id": "dem_001",
            "achievement_id": "ach_001",
            "total_score": 60.0,
            "model": "b2",
            "prompt_version": "b2-rule-v1",
        }
    ]

    def fake_rerank(items, version):
        updated = [
            dict(
                item,
                reranker_score=88.0,
                reranker_model="s16-hybrid",
                reranker_version="s16-hybrid-v1",
            )
            for item in items
        ]
        return updated, "s16-hybrid"

    def fake_p1(inputs, matches):
        for item in matches:
            item["model"] = "qwen3.8-flash"
            item["prompt_version"] = "v0.1"
        return False

    with (
        mock.patch("backend.tasks._set_status") as set_status,
        mock.patch("backend.tasks.match_loader.load_matching_inputs", return_value={}),
        mock.patch("backend.tasks._connect"),
        mock.patch("backend.tasks._compute_b2_matches", return_value=matches),
        mock.patch("backend.tasks._p1_rerank", side_effect=fake_p1),
        mock.patch("backend.tasks._existing_match_ids", return_value=set()),
        mock.patch("backend.tasks._insert_match") as insert_match,
        mock.patch("backend.tasks.rerank_matches", side_effect=fake_rerank),
    ):
        result = _run_match("demand", "dem_001", "run_123", "v0.1.2")

    assert result["status"] == "success"
    assert result["inserted"] == 1
    inserted = insert_match.call_args[0][1]
    assert inserted["total_score"] == 60.0
    assert inserted["reranker_score"] == 88.0
    assert inserted["reranker_model"] == "s16-hybrid"
    assert inserted["reranker_version"] == "s16-hybrid-v1"
    assert inserted["model"] == "qwen3.8-flash"
    assert inserted["prompt_version"] == "v0.1"
    configs = [
        call.kwargs["config"]
        for call in set_status.call_args_list
        if "config" in call.kwargs
    ]
    assert any(config.get("reranker") == "s16-hybrid" for config in configs)


def test_reranker_version_resolution(monkeypatch, tmp_path):
    v1_path = tmp_path / "s16_final_model.joblib"
    v2_path = tmp_path / "s16_v2_model.joblib"
    monkeypatch.delenv("RERANKER_VERSION", raising=False)
    monkeypatch.setenv("RERANKER_MODEL_PATH", str(v1_path))
    assert reranker.reranker_info()["version"] == "s16-hybrid-v1"

    monkeypatch.setenv("RERANKER_MODEL_PATH", str(v2_path))
    assert reranker.reranker_info()["version"] == "s16-hybrid-v2"

    monkeypatch.setenv("RERANKER_VERSION", "s16-hybrid-custom")
    assert reranker.reranker_info()["version"] == "s16-hybrid-custom"


def test_dynamic_objects_are_scored_without_static_b2():
    """HybridRerankerRuntime scores dynamic ach_user_*/dem_user_* via DB inputs."""
    import numpy as np
    from sklearn.feature_extraction.text import TfidfVectorizer
    from scripts.training.reranker_data import Dataset

    class ConstBinary:
        def predict_proba(self, frame):
            return np.tile(np.array([[0.2, 0.8]]), (len(frame), 1))

    class ConstReg:
        def predict(self, frame):
            return np.full(len(frame), 1.6)

    vec = TfidfVectorizer(analyzer="char", ngram_range=(2, 3), min_df=1)
    base_ach = {
        "ach_base": {
            "achievement_id": "ach_base",
            "title_original": "Sulfide solid electrolyte",
            "abstract_original": "High ionic conductivity sulfide electrolyte",
            "type": "article",
            "publication_year": 2024,
        }
    }
    base_dem = {
        "dem_base": {
            "demand_id": "dem_base",
            "title": "固态电解质需求",
            "pain_point": "室温电导率",
            "expected_solution": "硫化物路线",
            "tech_fields": ["electrolyte"],
            "required_trl": 5,
        }
    }
    mat = vec.fit_transform(["固态电解质需求 硫化物", "Sulfide solid electrolyte"])
    ds = Dataset(
        demands=base_dem,
        achievements=base_ach,
        labels={"ach_base": {"achievement_id": "ach_base", "tags": [], "extraction": {}}},
        profiles={},
        ach_vectors={"ach_base": np.array([1.0, 0.0], dtype=np.float32)},
        demand_vectors={"dem_base": np.array([1.0, 0.0], dtype=np.float32)},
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
        pairs=[],
        queries=[],
        pair_test_keys=set(),
        query_pair_keys=set(),
        tfidf_vectorizer=vec,
        ach_tfidf=mat[1:],
        ach_tfidf_ids=("ach_base",),
        demand_tfidf=mat[:1],
        demand_tfidf_ids=("dem_base",),
    )

    rt = object.__new__(reranker.HybridRerankerRuntime)
    rt.np = np
    import pandas as pd
    from scripts.training.reranker_data import pair_key

    rt.pd = pd
    rt.pair_key = pair_key
    rt.dataset = ds
    rt.binary_models = [ConstBinary()]
    rt.regression_models = [ConstReg()]
    rt.features = ["b2_total", "semantic_cosine", "tfidf_cosine", "b2_rank_pct", "primary_field_match"]
    rt.weights = (0.65, 0.15, 0.20)
    rt.version = "s16-hybrid-v2"

    live_inputs = {
        "demands": [
            {
                "demand_id": "dem_user_001",
                "title": "高安全硫化物固态电池中试",
                "pain_point": "界面稳定性不足",
                "expected_solution": "硫化物固态电解质",
                "tech_fields": ["electrolyte"],
                "required_trl": 5,
                "is_simulated": False,
            }
        ],
        "achievements": {
            "ach_user_001": {
                "achievement_id": "ach_user_001",
                "title_original": "Air-stable sulfide solid electrolyte",
                "abstract_original": "Sulfide electrolyte with 12 mS/cm conductivity.",
                "type": "article",
                "publication_year": 2025,
                "doi": "10.1000/test",
            }
        },
        "labels": {
            "ach_user_001": {
                "achievement_id": "ach_user_001",
                "tags": [
                    {
                        "dimension": "tech_field",
                        "code": "electrolyte",
                        "is_primary": True,
                        "confidence": 0.95,
                    }
                ],
                "extraction": {"trl": 4, "key_metrics": []},
            }
        },
        "profiles": {"ach_user_001": {"text": "空气稳定硫化物固态电解质"}},
        "ach_vectors": {"ach_user_001": [0.9, 0.1]},
        "demand_vectors": {"dem_user_001": [0.95, 0.05]},
    }
    matches = [
        {
            "match_id": "match_dem_005_ach_user_001",
            "demand_id": "dem_base",
            "achievement_id": "ach_user_001",
            "total_score": 70.0,
            "tag_score": 100.0,
            "semantic_score": 70.0,
        },
        {
            "match_id": "match_dem_user_001_ach_user_001",
            "demand_id": "dem_user_001",
            "achievement_id": "ach_user_001",
            "total_score": 80.0,
            "tag_score": 100.0,
            "semantic_score": 80.0,
        },
    ]

    scored = rt.rerank(matches, inputs=live_inputs)
    # Expected: 0.65 * 0.8 + 0.15 * (1.6/2) + 0.20 * (b2/100)
    assert scored[0]["reranker_score"] == round((0.65 * 0.8 + 0.15 * 0.8 + 0.20 * 0.70) * 100, 2)
    assert scored[1]["reranker_score"] == round((0.65 * 0.8 + 0.15 * 0.8 + 0.20 * 0.80) * 100, 2)
    assert scored[0]["reranker_model"] == "s16-hybrid"
    assert scored[1]["reranker_version"] == "s16-hybrid-v2"


def test_load_dataset_works_without_matches_b2_file(tmp_path):
    """PR #69 note #3: missing matches_b2_v0.1.2.jsonl must not crash load_dataset."""
    import json
    from scripts.training import reranker_data

    proc = tmp_path / "processed"
    ev = tmp_path / "eval"
    proc.mkdir()
    ev.mkdir()

    def dump(path, rows):
        path.write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
            encoding="utf-8",
        )

    dump(proc / "demands_v0.1.2.jsonl", [{"demand_id": "dem_1", "title": "固态电解质", "tech_fields": ["electrolyte"], "required_trl": 5}])
    dump(proc / "achievements_clean_v0.1.2.jsonl", [{"achievement_id": "ach_1", "title_original": "Sulfide", "abstract_original": "Solid electrolyte"}])
    dump(proc / "achievements_labeled_v0.1.2.jsonl", [{"achievement_id": "ach_1", "tags": [{"dimension": "tech_field", "code": "electrolyte", "is_primary": True, "confidence": 0.9}], "extraction": {"trl": 4}}])
    dump(proc / "capability_profiles_v0.1.2.jsonl", [{"achievement_id": "ach_1", "text": "固态电解质"}])
    dump(proc / "embeddings_v0.1.2.jsonl", [
        {"object_type": "achievement", "object_id": "ach_1", "vector": [1.0, 0.0]},
        {"object_type": "demand", "object_id": "dem_1", "vector": [1.0, 0.0]},
    ])
    # Deliberately omit matches_b2_v0.1.2.jsonl, pair_labels, retrieval_queries
    ds = reranker_data.load_dataset(tmp_path)
    assert ds.b2 == {}
    assert ds.pairs == []
    assert ds.queries == []
    assert ds.tfidf_vectorizer is not None
