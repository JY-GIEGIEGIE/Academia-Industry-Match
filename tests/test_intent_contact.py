# ============================================================
# S-19 合作意向真实与模拟联系方式披露接口测试
#
# 功能说明：
# 1. 验证 GET /intents/{intent_id}/contact 路由及响应结构
# 2. 验证未认证用户返回 401 / 40101
# 3. 验证不存在的意向返回 404 / 40401
# 4. 验证非合作参与者返回 403 / 40301
# 5. 验证未确认或未开放联系方式的意向返回 403
# 6. 验证双方均为演示账号时返回模拟联系方式
# 7. 验证双方均为真实账号时返回已注册联系方式
# 8. 验证真实与演示账号混合场景的独立标记
# 9. 验证真实账号可返回 null 邮箱和电话
# 10. 验证未授权请求不执行联系方式数据库查询
# 11. 验证不返回密码或其他内部敏感字段
# 12. 所有数据库操作均使用 Mock，不连接真实 PostgreSQL
#
# 测试方式：pytest + FastAPI TestClient + MagicMock
# 测试文件：tests/test_intent_contact.py
# ============================================================

import pytest
from fastapi import HTTPException

from backend.main import app
from backend.routers import intents
from tests.conftest import (
    ENTERPRISE,
    OTHER_RESEARCHER,
    RESEARCHER,
)


URL = "/api/v1/intents/intent_test/contact"


def make_intent(status="confirmed", revealed=True):
    return {
        "intent_id": "intent_test",
        "achievement_id": "ach_test",
        "demand_id": "dem_test",
        "researcher_id": RESEARCHER["user_id"],
        "enterprise_id": ENTERPRISE["user_id"],
        "initiator_user_id": RESEARCHER["user_id"],
        "status": status,
        "contact_revealed": revealed,
    }


def make_account(user, is_demo=False):
    return {
        "user_id": user["user_id"],
        "display_name": user["display_name"],
        "organization": "测试机构",
        "contact_email": f"{user['username']}@example.com",
        "contact_phone": "123-456-7890",
        "is_demo": is_demo,
    }


def setup_contact(
    monkeypatch,
    db,
    *,
    researcher_demo=False,
    enterprise_demo=False,
    status="confirmed",
    revealed=True,
):
    monkeypatch.setattr(
        intents,
        "get_intent",
        lambda db, intent_id: make_intent(status, revealed),
    )

    accounts = [
        make_account(RESEARCHER, researcher_demo),
        make_account(ENTERPRISE, enterprise_demo),
    ]

    db.execute.return_value.mappings.return_value.all.return_value = (
        accounts
    )


def test_contact_route_registered():
    paths = app.openapi()["paths"]

    assert "/api/v1/intents/{intent_id}/contact" in paths
    assert "get" in paths[
        "/api/v1/intents/{intent_id}/contact"
    ]


def test_contact_requires_auth(client, db):
    response = client.get(URL)

    assert response.status_code == 401
    assert response.json()["code"] == 40101
    db.execute.assert_not_called()


def test_contact_missing_intent(researcher, db, monkeypatch):
    def missing(db, intent_id):
        raise HTTPException(
            status_code=404,
            detail="Intent not found",
        )

    monkeypatch.setattr(intents, "get_intent", missing)

    response = researcher.get(URL)

    assert response.status_code == 404
    assert response.json()["code"] == 40401
    db.execute.assert_not_called()


def test_contact_forbids_unrelated_user(
    client, login_as, db, monkeypatch
):
    login_as(OTHER_RESEARCHER)
    setup_contact(monkeypatch, db)

    response = client.get(URL)

    assert response.status_code == 403
    assert response.json()["code"] == 40301
    db.execute.assert_not_called()


@pytest.mark.parametrize(
    "status,revealed",
    [
        ("expressed", False),
        ("declined", False),
        ("closed", False),
        ("confirmed", False),
    ],
)
def test_contact_requires_confirmation(
    researcher, db, monkeypatch, status, revealed
):
    setup_contact(
        monkeypatch,
        db,
        status=status,
        revealed=revealed,
    )

    response = researcher.get(URL)

    assert response.status_code == 403
    assert response.json()["code"] == 40301
    db.execute.assert_not_called()


def test_contact_both_demo(researcher, db, monkeypatch):
    setup_contact(
        monkeypatch,
        db,
        researcher_demo=True,
        enterprise_demo=True,
    )

    response = researcher.get(URL)

    assert response.status_code == 200, response.text
    data = response.json()["data"]

    assert data["is_simulated"] is True
    assert data["researcher_contact"]["is_simulated"] is True
    assert data["enterprise_contact"]["is_simulated"] is True
    assert (
        data["researcher_contact"]["email"]
        == "researcher@example.invalid"
    )
    assert (
        data["enterprise_contact"]["email"]
        == "enterprise@example.invalid"
    )


def test_contact_both_real(researcher, db, monkeypatch):
    setup_contact(monkeypatch, db)

    response = researcher.get(URL)

    assert response.status_code == 200, response.text
    data = response.json()["data"]

    assert data["is_simulated"] is False
    assert data["researcher_contact"]["is_simulated"] is False
    assert data["enterprise_contact"]["is_simulated"] is False
    assert (
        data["researcher_contact"]["name"]
        == RESEARCHER["display_name"]
    )
    assert (
        data["researcher_contact"]["email"]
        == f"{RESEARCHER['username']}@example.com"
    )


@pytest.mark.parametrize(
    "researcher_demo,enterprise_demo",
    [(True, False), (False, True)],
)
def test_contact_mixed_accounts(
    researcher,
    db,
    monkeypatch,
    researcher_demo,
    enterprise_demo,
):
    setup_contact(
        monkeypatch,
        db,
        researcher_demo=researcher_demo,
        enterprise_demo=enterprise_demo,
    )

    response = researcher.get(URL)

    assert response.status_code == 200, response.text
    data = response.json()["data"]

    assert data["is_simulated"] is False
    assert (
        data["researcher_contact"]["is_simulated"]
        is researcher_demo
    )
    assert (
        data["enterprise_contact"]["is_simulated"]
        is enterprise_demo
    )


def test_contact_allows_missing_optional_details(
    researcher, db, monkeypatch
):
    setup_contact(monkeypatch, db)

    accounts = [
        make_account(RESEARCHER),
        make_account(ENTERPRISE),
    ]

    accounts[0]["contact_email"] = None
    accounts[0]["contact_phone"] = None

    db.execute.return_value.mappings.return_value.all.return_value = (
        accounts
    )

    response = researcher.get(URL)

    assert response.status_code == 200, response.text
    contact = response.json()["data"]["researcher_contact"]

    assert contact["email"] is None
    assert contact["phone"] is None


def test_contact_recipient_can_access(
    client, login_as, db, monkeypatch
):
    login_as(ENTERPRISE)
    setup_contact(monkeypatch, db)

    response = client.get(URL)

    assert response.status_code == 200


def test_contact_uses_publisher_accounts(
    researcher, db, monkeypatch
):
    setup_contact(monkeypatch, db)

    response = researcher.get(URL)

    assert response.status_code == 200

    sql = str(db.execute.call_args.args[0])
    params = db.execute.call_args.args[1]

    assert "FROM app_user" in sql
    assert "is_demo" in sql
    assert params["researcher_id"] == RESEARCHER["user_id"]
    assert params["enterprise_id"] == ENTERPRISE["user_id"]


def test_contact_no_sensitive_internal_fields(
    researcher, db, monkeypatch
):
    setup_contact(monkeypatch, db)

    response = researcher.get(URL)

    assert response.status_code == 200

    content = response.json()["data"]
    assert "password_hash" not in str(content)
    assert "initiator_user_id" not in content
    assert "user_id" not in content["researcher_contact"]


def test_contact_is_read_only(researcher, db, monkeypatch):
    setup_contact(monkeypatch, db)

    response = researcher.get(URL)

    assert response.status_code == 200
    assert db.execute.call_count == 1
    db.commit.assert_not_called()
    db.rollback.assert_not_called()
