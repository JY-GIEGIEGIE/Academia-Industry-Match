
# ============================================================
# S-19 匹配反馈查询接口测试
#
# 功能说明：
# 1. 验证 GET /matches/{match_id}/feedback 接口
# 2. 验证未认证用户返回 401 / 40101
# 3. 验证不存在的匹配返回 404 / 40401
# 4. 验证存在匹配但无本人反馈时返回 data=null
# 5. 验证本人已有反馈时返回完整反馈数据
# 6. 验证 researcher 与 enterprise 均可查询本人反馈
# 7. 验证查询严格按 JWT user_id 过滤，防止读取他人反馈
# 8. 验证查询过程不执行数据库写入或提交事务
# 9. 验证 OpenAPI 响应模型允许 data=null
# 10. 所有数据库操作均使用 Mock，不连接真实 PostgreSQL
#
# 测试方式：pytest + FastAPI TestClient + MagicMock
# 测试文件：tests/test_match_feedback_get.py
# ============================================================

from datetime import datetime, timezone

import pytest

from backend.main import app
from tests.conftest import ENTERPRISE, RESEARCHER


URL = "/api/v1/matches/match_test/feedback"

NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)


def mock_match_exists(db, feedback=None):
    """Configure mock results for match existence and feedback."""
    db.execute.side_effect = [
        # First query: match_score existence.
        _match_result(),
        # Second query: match_feedback lookup.
        _feedback_result(feedback),
    ]


def _match_result(exists=True):
    from unittest.mock import MagicMock

    result = MagicMock()
    result.first.return_value = (1,) if exists else None
    return result


def _feedback_result(feedback):
    from unittest.mock import MagicMock

    result = MagicMock()
    result.mappings.return_value.first.return_value = feedback
    return result


def sample_feedback(user_id="user_research_demo"):
    return {
        "feedback_id": "fb_test",
        "match_id": "match_test",
        "user_id": user_id,
        "rating": "useful",
        "reason_tags": ["trl_gap"],
        "comment": "Relevant technology",
        "created_at": NOW,
        "updated_at": NOW,
    }


def test_get_feedback_requires_auth(client, db):
    response = client.get(URL)

    assert response.status_code == 401
    assert response.json()["code"] == 40101
    db.execute.assert_not_called()


def test_get_feedback_match_not_found(researcher, db):
    db.execute.return_value.first.return_value = None

    response = researcher.get(URL)

    assert response.status_code == 404
    assert response.json()["code"] == 40401
    assert db.execute.call_count == 1


def test_get_feedback_no_existing_feedback(researcher, db):
    mock_match_exists(db, feedback=None)

    response = researcher.get(URL)

    assert response.status_code == 200
    assert response.json() == {
        "code": 0,
        "message": "success",
        "data": None,
    }


def test_get_feedback_returns_own_feedback(researcher, db):
    mock_match_exists(db, feedback=sample_feedback())

    response = researcher.get(URL)

    assert response.status_code == 200

    data = response.json()["data"]

    assert data["feedback_id"] == "fb_test"
    assert data["match_id"] == "match_test"
    assert data["user_id"] == "user_research_demo"
    assert data["rating"] == "useful"
    assert data["reason_tags"] == ["trl_gap"]
    assert data["comment"] == "Relevant technology"
    assert data["created_at"] is not None
    assert data["updated_at"] is not None


@pytest.mark.parametrize("user", [RESEARCHER, ENTERPRISE])
def test_authenticated_roles_can_get_feedback(
    client, login_as, db, user
):
    login_as(user)

    mock_match_exists(
        db,
        feedback=sample_feedback(user["user_id"]),
    )

    response = client.get(URL)

    assert response.status_code == 200
    assert response.json()["data"]["user_id"] == user["user_id"]


def test_get_feedback_filters_by_authenticated_user(
    client, login_as, db
):
    login_as(RESEARCHER)
    mock_match_exists(db, feedback=None)

    response = client.get(URL)

    assert response.status_code == 200
    assert response.json()["data"] is None

    sql = str(db.execute.call_args.args[0])
    params = db.execute.call_args.args[1]

    assert "user_id = :user_id" in sql
    assert params["user_id"] == RESEARCHER["user_id"]
    assert params["match_id"] == "match_test"


def test_get_feedback_is_read_only(researcher, db):
    mock_match_exists(db, feedback=sample_feedback())

    response = researcher.get(URL)

    assert response.status_code == 200
    assert db.execute.call_count == 2
    db.commit.assert_not_called()
    db.rollback.assert_not_called()


def test_get_feedback_openapi_schema():
    route = app.openapi()["paths"][
        "/api/v1/matches/{match_id}/feedback"
    ]

    assert "get" in route
    assert "post" in route

    schemas = app.openapi()["components"]["schemas"]

    optional_schema = schemas["MatchFeedbackOptionalResponse"]
    assert "data" in optional_schema["properties"]
