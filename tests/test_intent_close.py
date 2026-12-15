# ============================================================
# S-19 合作意向关闭接口测试
#
# 功能说明：
# 1. 验证 POST /intents/{intent_id}/close 路由注册
# 2. 验证未认证用户返回 401 / 40101
# 3. 验证不存在的意向返回 404 / 40401
# 4. 验证发起方和接收方均可关闭 expressed 意向
# 5. 验证非合作参与者返回 403 / 40301
# 6. 验证 confirmed、declined、closed 状态返回 409
# 7. 验证关闭后写入 closed_at 并关闭联系方式披露
# 8. 验证状态更新使用行锁及条件更新
# 9. 验证数据库异常及并发更新冲突处理
# 10. 验证返回完整意向信息，包括 note 与 closed_at
# 11. 数据库操作均使用 Mock，不连接真实 PostgreSQL
#
# 测试方式：pytest + FastAPI TestClient + MagicMock
# 测试文件：tests/test_intent_close.py
# ============================================================

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from backend.main import app
from backend.routers import intents
from tests.conftest import (
    ENTERPRISE,
    OTHER_RESEARCHER,
    RESEARCHER,
)


URL = "/api/v1/intents/intent_test/close"
NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)


def sample_intent(status="expressed"):
    return {
        "intent_id": "intent_test",
        "achievement_id": "ach_test",
        "demand_id": "dem_test",
        "initiator_user_id": RESEARCHER["user_id"],
        "researcher_id": RESEARCHER["user_id"],
        "enterprise_id": ENTERPRISE["user_id"],
        "achievement_title": "Test achievement",
        "demand_title": "Test demand",
        "status": status,
        "contact_revealed": False,
        "note": "希望讨论合作",
        "closed_at": None,
        "created_at": NOW,
        "updated_at": NOW,
    }


def setup_close(monkeypatch, db, status="expressed", rowcount=1):
    """Mock the locked intent, UPDATE result, and refreshed intent."""
    original = sample_intent(status)
    updated = {
        **original,
        "status": "closed",
        "closed_at": NOW,
        "contact_revealed": False,
    }

    calls = []

    def fake_get_intent(db, intent_id, lock=False):
        calls.append(lock)
        return original if lock else updated

    monkeypatch.setattr(intents, "get_intent", fake_get_intent)
    monkeypatch.setattr(
        intents, "latest_match_id",
        lambda db, achievement_id, demand_id: None,
    )

    db.execute.return_value.rowcount = rowcount
    return calls


def test_close_route_registered():
    paths = app.openapi()["paths"]
    assert "post" in paths["/api/v1/intents/{intent_id}/close"]


def test_close_requires_auth(client, db):
    response = client.post(URL)

    assert response.status_code == 401
    assert response.json()["code"] == 40101
    db.execute.assert_not_called()


def test_close_missing_intent(researcher, db, monkeypatch):
    from fastapi import HTTPException

    def missing(db, intent_id, lock=False):
        raise HTTPException(404, "Intent not found")

    monkeypatch.setattr(intents, "get_intent", missing)

    response = researcher.post(URL)

    assert response.status_code == 404
    assert response.json()["code"] == 40401
    db.rollback.assert_called_once()
    db.commit.assert_not_called()


@pytest.mark.parametrize("user", [RESEARCHER, ENTERPRISE])
def test_both_participants_can_close(
    client, login_as, db, monkeypatch, user
):
    login_as(user)
    calls = setup_close(monkeypatch, db)

    response = client.post(URL)

    assert response.status_code == 200, response.text

    data = response.json()["data"]
    assert data["status"] == "closed"
    assert data["closed_at"] is not None
    assert data["contact_revealed"] is False
    assert data["note"] == "希望讨论合作"

    assert calls == [True, False]
    db.commit.assert_called_once()


def test_unrelated_user_cannot_close(
    client, login_as, db, monkeypatch
):
    login_as(OTHER_RESEARCHER)
    setup_close(monkeypatch, db)

    response = client.post(URL)

    assert response.status_code == 403
    assert response.json()["code"] == 40301
    db.commit.assert_not_called()


@pytest.mark.parametrize(
    "status",
    ["confirmed", "declined", "closed"],
)
def test_only_expressed_can_close(
    researcher, db, monkeypatch, status
):
    setup_close(monkeypatch, db, status=status)

    response = researcher.post(URL)

    assert response.status_code == 409
    assert response.json()["code"] == 40901
    db.commit.assert_not_called()


def test_close_updates_required_fields(researcher, db, monkeypatch):
    setup_close(monkeypatch, db)

    response = researcher.post(URL)

    assert response.status_code == 200

    sql = str(db.execute.call_args.args[0])
    params = db.execute.call_args.args[1]

    assert "status = 'closed'" in sql
    assert "closed_at = now()" in sql
    assert "contact_revealed = false" in sql
    assert "updated_at = now()" in sql
    assert "status = 'expressed'" in sql
    assert params["intent_id"] == "intent_test"


def test_concurrent_status_change(
    researcher, db, monkeypatch
):
    setup_close(monkeypatch, db, rowcount=0)

    response = researcher.post(URL)

    assert response.status_code == 409
    assert response.json()["code"] == 40901
    db.rollback.assert_called_once()
    db.commit.assert_not_called()


def test_database_failure_rolls_back(
    researcher, db, monkeypatch
):
    setup_close(monkeypatch, db)
    db.execute.side_effect = RuntimeError("DB failure")

    with pytest.raises(RuntimeError, match="DB failure"):
        researcher.post(URL)

    db.rollback.assert_called_once()
    db.commit.assert_not_called()
