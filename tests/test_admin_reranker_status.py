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

    response = admin.get(URL)

    assert response.status_code == 200
    assert response.json()["data"]["offline_evaluation"] is None
