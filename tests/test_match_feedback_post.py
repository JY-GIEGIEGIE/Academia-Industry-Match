# ============================================================
# S-19 匹配反馈提交与幂等更新接口测试
#
# 功能说明：
# 1. 验证 POST /matches/{match_id}/feedback 接口
# 2. 验证未认证用户返回 401 / 40101
# 3. 验证 researcher 与 enterprise 均可提交匹配反馈
# 4. 验证反馈 user_id 从认证信息获取，禁止客户端代提交
# 5. 验证不存在的 match_id 返回 404 / 40401
# 6. 验证非法 rating、reason_tags 及超长 comment 返回 422
# 7. 验证重复 reason_tags 被拒绝
# 8. 验证 irrelevant 评分允许不提供 reason_tags
# 9. 验证 PostgreSQL ON CONFLICT 实现反馈幂等更新
# 10. 验证更新时保留 feedback_id 与 created_at
# 11. 验证数据库异常触发事务回滚
# 12. 所有数据库操作均使用 Mock，不连接真实 PostgreSQL
#
# 测试方式：pytest + FastAPI TestClient + MagicMock
# 测试文件：tests/test_match_feedback_post.py
# ============================================================

import json
from datetime import datetime, timezone

import pytest

from tests.conftest import RESEARCHER, ENTERPRISE

URL = "/api/v1/matches/match_test/feedback"

NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)


def mock_feedback(db, user_id="user_research_demo"):
    db.execute.return_value.mappings.return_value.first.return_value = {
        "feedback_id": "fb_existing",
        "match_id": "match_test",
        "user_id": user_id,
        "rating": "useful",
        "reason_tags": ["trl_gap"],
        "comment": None,
        "created_at": NOW,
        "updated_at": NOW,
    }


def test_feedback_requires_auth(client, db):
    response = client.post(
        URL, json={"rating": "useful"}
    )
    assert response.status_code == 401
    assert response.json()["code"] == 40101
    db.execute.assert_not_called()


@pytest.mark.parametrize("user", [RESEARCHER, ENTERPRISE])
def test_any_authenticated_role_can_submit(
    client, login_as, db, user
):
    login_as(user)
    mock_feedback(db, user["user_id"])

    response = client.post(
        URL,
        json={"rating": "useful", "reason_tags": ["trl_gap"]},
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["user_id"] == user["user_id"]
    assert db.execute.call_args.args[1]["user_id"] == user["user_id"]
    db.commit.assert_called_once()


def test_nonexistent_match_returns_404(researcher, db):
    db.execute.return_value.mappings.return_value.first.return_value = None

    response = researcher.post(
        URL, json={"rating": "useful"}
    )

    assert response.status_code == 404
    assert response.json()["code"] == 40401
    db.rollback.assert_called_once()
    db.commit.assert_not_called()


@pytest.mark.parametrize("payload", [
    {"rating": "invalid"},
    {"rating": "useful", "reason_tags": ["invalid"]},
    {"rating": "useful", "reason_tags": ["trl_gap", "trl_gap"]},
    {"rating": "useful", "comment": "A" * 301},
    {"rating": "useful", "user_id": "another_user"},
])
def test_invalid_feedback_returns_422(researcher, db, payload):
    response = researcher.post(URL, json=payload)

    assert response.status_code == 422
    assert response.json()["code"] == 42201
    db.execute.assert_not_called()


def test_irrelevant_without_reason_is_valid(researcher, db):
    mock_feedback(db)

    response = researcher.post(
        URL, json={"rating": "irrelevant"}
    )

    assert response.status_code == 200
    assert json.loads(
        db.execute.call_args.args[1]["reason_tags"]
    ) == []


def test_feedback_uses_upsert(researcher, db):
    mock_feedback(db)

    response = researcher.post(
        URL, json={"rating": "useful"}
    )

    assert response.status_code == 200

    sql = str(db.execute.call_args.args[0])
    assert "ON CONFLICT (match_id, user_id)" in sql

    update_sql = sql.split("DO UPDATE SET")[1].split("RETURNING")[0]

    assert "feedback_id =" not in update_sql
    assert "created_at =" not in update_sql
    assert "updated_at = now()" in update_sql


def test_database_error_rolls_back(researcher, db):
    db.execute.side_effect = RuntimeError("DB failure")

    with pytest.raises(RuntimeError, match="DB failure"):
        researcher.post(URL, json={"rating": "useful"})

    db.rollback.assert_called_once()
    db.commit.assert_not_called()
