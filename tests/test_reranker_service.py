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
