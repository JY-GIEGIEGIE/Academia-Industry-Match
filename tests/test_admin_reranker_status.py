# ============================================================
# S-19 管理员 Reranker 状态接口测试
#
# 功能说明：
# 1. 验证路由注册
# 2. 验证未登录用户返回 401
# 3. 验证非管理员返回 403
# 4. 验证管理员获取 Reranker 开关状态
# 5. 验证模型名称、版本及文件可用性
# 6. 验证离线评测摘要字段
# 7. 验证缺失评测文件时返回 null
# 8. 验证敏感路径及配置不出现在响应中
# 9. 验证接口不访问或修改数据库
#
# 测试方式：pytest + FastAPI TestClient + MagicMock
# ============================================================

import pytest

from backend.main import app
from backend.routers import admin as admin_module
from tests.conftest import RESEARCHER, ENTERPRISE


URL = "/api/v1/admin/reranker/status"

ADMIN = {
    "user_id": "user_admin_demo",
    "username": "admin_demo",
    "role": "admin",
    "display_name": "管理员",
}


@pytest.fixture
def admin(client, login_as):
    login_as(ADMIN)
    return client


def mock_info(monkeypatch, enabled=False):
    monkeypatch.setattr(
        admin_module,
        "reranker_info",
        lambda: {
            "enabled": enabled,
            "model": "s16-hybrid",
            "version": "s16-hybrid-v1",
            "supported_dataset_version": "v0.1.2",
            "model_exists": True,
            "model_path": "/private/models/secret-model.joblib",
        },
    )


def test_route_registered():
    assert "get" in app.openapi()["paths"][URL]


def test_requires_authentication(client, db):
    response = client.get(URL)

    assert response.status_code == 401
    assert response.json()["code"] == 40101
    db.execute.assert_not_called()


@pytest.mark.parametrize("user", [RESEARCHER, ENTERPRISE])
def test_forbids_non_admin(client, login_as, db, user):
    login_as(user)

    response = client.get(URL)

    assert response.status_code == 403
    assert response.json()["code"] == 40301
    db.execute.assert_not_called()


@pytest.mark.parametrize("enabled", [False, True])
def test_reranker_status(admin, monkeypatch, enabled):
    mock_info(monkeypatch, enabled=enabled)

    monkeypatch.setattr(
        admin_module,
        "load_reranker_evaluation",
        lambda: None,
    )
    monkeypatch.setattr(
        admin_module,
        "load_feedback_retraining",
        lambda: None,
    )

    response = admin.get(URL)

    assert response.status_code == 200, response.text

    data = response.json()["data"]

    assert data["enabled"] is enabled
    assert data["model"] == "s16-hybrid"
    assert data["version"] == "s16-hybrid-v1"
    assert data["supported_dataset_version"] == "v0.1.2"
    assert data["model_available"] is True

    assert data["offline_evaluation"] is None
    assert data["feedback_retraining"] is None


def test_offline_evaluation_summary(admin, monkeypatch):
    mock_info(monkeypatch)

    monkeypatch.setattr(
        admin_module,
        "load_reranker_evaluation",
        lambda: {
            "pair_auc": 0.9364,
            "b2_pair_auc": 0.8904,
            "query_ndcg_at_10": 0.8465,
            "b2_query_ndcg_at_10": 0.8076,
            "query_pair_auc": 0.9010,
            "b2_query_pair_auc": 0.8620,
        },
    )
    monkeypatch.setattr(
        admin_module,
        "load_feedback_retraining",
        lambda: None,
    )

    response = admin.get(URL)

    assert response.status_code == 200

    metrics = response.json()["data"]["offline_evaluation"]

    assert metrics["pair_auc"] == 0.9364
    assert metrics["b2_pair_auc"] == 0.8904
    assert metrics["query_ndcg_at_10"] == 0.8465
    assert metrics["b2_query_ndcg_at_10"] == 0.8076


def test_does_not_expose_sensitive_paths(admin, monkeypatch):
    mock_info(monkeypatch)

    monkeypatch.setattr(
        admin_module,
        "load_reranker_evaluation",
        lambda: None,
    )
    monkeypatch.setattr(
        admin_module,
        "load_feedback_retraining",
        lambda: None,
    )

    response = admin.get(URL)

    assert response.status_code == 200

    data = response.json()["data"]

    assert "model_path" not in data
    assert "secret-model.joblib" not in response.text
    assert "/private/models/" not in response.text


def test_endpoint_is_read_only(admin, db, monkeypatch):
    mock_info(monkeypatch)

    monkeypatch.setattr(
        admin_module,
        "load_reranker_evaluation",
        lambda: None,
    )
    monkeypatch.setattr(
        admin_module,
        "load_feedback_retraining",
        lambda: None,
    )

    response = admin.get(URL)

    assert response.status_code == 200

    db.execute.assert_not_called()
    db.commit.assert_not_called()
    db.rollback.assert_not_called()


def test_missing_metrics_returns_null(admin, monkeypatch):
    mock_info(monkeypatch)

    monkeypatch.setattr(
        admin_module,
        "load_reranker_evaluation",
        lambda: None,
    )
    monkeypatch.setattr(
        admin_module,
        "load_feedback_retraining",
        lambda: None,
    )

    response = admin.get(URL)

    assert response.status_code == 200
    assert response.json()["data"]["offline_evaluation"] is None
    assert response.json()["data"]["feedback_retraining"] is None


def test_feedback_retraining_summary(admin, monkeypatch):
    mock_info(monkeypatch)
    monkeypatch.setattr(admin_module, "load_reranker_evaluation", lambda: None)
    monkeypatch.setattr(
        admin_module,
        "load_feedback_retraining",
        lambda: {
            "baseline_version": "s16-hybrid-v1",
            "candidate_version": "s16-hybrid-v2",
            "base_weak_rows": 1392,
            "feedback_rows_used": 54,
            "intent_rows_used": 4,
            "excluded_eval_overlaps": 2,
            "v1_pair_auc": 0.9364,
            "v2_pair_auc": 0.9412,
            "pair_auc_delta": 0.0048,
            "v1_query_pair_auc": 0.9010,
            "v2_query_pair_auc": 0.9055,
            "query_pair_auc_delta": 0.0045,
            "v1_query_ndcg_at_10": 0.8465,
            "v2_query_ndcg_at_10": 0.8510,
            "query_ndcg_at_10_delta": 0.0045,
        },
    )

    response = admin.get(URL)
    assert response.status_code == 200
    fb = response.json()["data"]["feedback_retraining"]
    assert fb["baseline_version"] == "s16-hybrid-v1"
    assert fb["candidate_version"] == "s16-hybrid-v2"
    assert fb["excluded_eval_overlaps"] == 2
    assert fb["v2_pair_auc"] == 0.9412


def test_load_feedback_retraining_from_artifact(tmp_path, monkeypatch):
    import json

    interim = tmp_path / "interim"
    interim.mkdir()
    artifact = interim / "s16_v2_metrics.json"
    artifact.write_bytes(
        json.dumps(
            {
                "baseline_version": "s16-hybrid-v1",
                "candidate_version": "s16-hybrid-v2",
                "secret_path": "/private/server/model.joblib",
                "audit": {
                    "base_weak_rows": 1392,
                    "feedback_rows_used": 50,
                    "intent_pairs_used": 3,
                    "excluded_eval_overlaps": 2,
                },
                "v1": {
                    "pairs": {"auc": 0.9364},
                    "query_pairs": {"auc": 0.901},
                    "queries": {"mean_ndcg_at_10": 0.8465},
                },
                "v2": {
                    "pairs": {"auc": float("nan")},
                    "query_pairs": {"auc": 0.904},
                    "queries": {"mean_ndcg_at_10": 0.85},
                },
                "comparison": {
                    "pair_auc_delta": 0.0,
                    "query_pair_auc_delta": 0.003,
                    "query_ndcg_at_10_delta": 0.0035,
                },
            }
        ).encode("utf-8")
    )
    monkeypatch.setenv("AIM_DATA_DIR", str(tmp_path))

    result = admin_module.load_feedback_retraining()
    assert result is not None
    assert result["candidate_version"] == "s16-hybrid-v2"
    assert result["v2_pair_auc"] is None  # NaN sanitized to None
    assert result["feedback_rows_used"] == 50
    assert "secret_path" not in result
    assert "/private/server/" not in json.dumps(result)


def test_load_feedback_retraining_missing_returns_none(tmp_path, monkeypatch):
    monkeypatch.setenv("AIM_DATA_DIR", str(tmp_path))
    assert admin_module.load_feedback_retraining() is None
