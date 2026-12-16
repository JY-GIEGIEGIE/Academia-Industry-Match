# ============================================================
# S-19 合作意向待处理数量查询接口测试
#
# 功能说明：
# 1. 验证 GET /intents/unread-count 路由及响应模型
# 2. 验证未认证用户返回 401 / 40101
# 3. 验证 researcher 和 enterprise 均可查询待处理数量
# 4. 验证仅统计接收方收到的 expressed 意向
# 5. 验证排除当前用户自己发起的合作意向
# 6. 验证 confirmed、declined、closed 状态不计入
# 7. 验证没有待处理意向时返回 0
# 8. 验证 SQL 严格使用当前 JWT 用户的 user_id
# 9. 验证查询只读，不执行数据库提交或回滚
# 10. 所有数据库操作均使用 Mock，不连接真实 PostgreSQL
#
# 测试方式：pytest + FastAPI TestClient + MagicMock
# 测试文件：tests/test_intent_unread_count.py
# ============================================================

import pytest

from backend.main import app
from tests.conftest import ENTERPRISE, RESEARCHER


URL = "/api/v1/intents/unread-count"


def mock_count(db, count):
    db.execute.return_value.scalar_one.return_value = count


def test_unread_count_route_registered():
    paths = app.openapi()["paths"]

    assert URL in paths
    assert "get" in paths[URL]


def test_unread_count_requires_auth(client, db):
    response = client.get(URL)

    assert response.status_code == 401
    assert response.json()["code"] == 40101
    db.execute.assert_not_called()


@pytest.mark.parametrize("user", [RESEARCHER, ENTERPRISE])
def test_participants_can_get_unread_count(
    client, login_as, db, user
):
    login_as(user)
    mock_count(db, 2)

    response = client.get(URL)

    assert response.status_code == 200, response.text
    assert response.json() == {
        "code": 0,
        "message": "success",
        "data": {
            "pending_confirm_count": 2,
        },
    }


def test_unread_count_empty(researcher, db):
    mock_count(db, 0)

    response = researcher.get(URL)

    assert response.status_code == 200
    assert response.json()["data"]["pending_confirm_count"] == 0


def test_unread_count_uses_jwt_user(researcher, db):
    mock_count(db, 3)

    response = researcher.get(URL)

    assert response.status_code == 200

    sql = str(db.execute.call_args.args[0])
    params = db.execute.call_args.args[1]

    assert params["user_id"] == RESEARCHER["user_id"]
    assert "i.initiator_user_id <> :user_id" in sql
    assert "a.publisher_user_id = :user_id" in sql
    assert "d.publisher_user_id = :user_id" in sql


def test_unread_count_only_expressed(researcher, db):
    mock_count(db, 1)

    response = researcher.get(URL)

    assert response.status_code == 200

    sql = str(db.execute.call_args.args[0])

    assert "i.status = 'expressed'" in sql
    assert "i.initiator_user_id <> :user_id" in sql


def test_unread_count_is_read_only(researcher, db):
    mock_count(db, 2)

    response = researcher.get(URL)

    assert response.status_code == 200
    assert db.execute.call_count == 1

    db.commit.assert_not_called()
    db.rollback.assert_not_called()
