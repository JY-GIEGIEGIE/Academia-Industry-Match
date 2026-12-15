
# ============================================================
# S-19 当前用户历史匹配反馈分页查询接口测试
#
# 功能说明：
# 1. 验证 GET /feedback/mine 接口及 OpenAPI 路由注册
# 2. 验证未认证用户返回 401 / 40101
# 3. 验证默认分页参数 page=1、page_size=20
# 4. 验证自定义分页参数及 OFFSET 计算正确
# 5. 验证仅返回当前 JWT 用户的反馈记录
# 6. 验证结果按 updated_at DESC 排序
# 7. 验证空结果返回 items=[] 及正确分页信息
# 8. 验证非法分页参数返回 422 / 42201
# 9. 验证查询为只读操作，不提交或回滚事务
# 10. 所有数据库操作均使用 Mock，不连接真实 PostgreSQL
#
# 测试方式：pytest + FastAPI TestClient + MagicMock
# 测试文件：tests/test_match_feedback_mine.py
# ============================================================

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from backend.main import app
from tests.conftest import RESEARCHER


URL = "/api/v1/feedback/mine"

NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)


def make_feedback(feedback_id, user_id="user_research_demo"):
    return {
        "feedback_id": feedback_id,
        "match_id": f"match_{feedback_id}",
        "user_id": user_id,
        "rating": "useful",
        "reason_tags": ["trl_gap"],
        "comment": None,
        "created_at": NOW,
        "updated_at": NOW,
    }


def mock_feedback_list(db, total, rows):
    """Mock the count query and paginated feedback query."""
    count_result = MagicMock()
    count_result.scalar_one.return_value = total

    list_result = MagicMock()
    list_result.mappings.return_value.all.return_value = rows

    db.execute.side_effect = [
        count_result,
        list_result,
    ]


def test_feedback_mine_route_registered():
    paths = app.openapi()["paths"]

    assert "/api/v1/feedback/mine" in paths
    assert "get" in paths["/api/v1/feedback/mine"]


def test_feedback_mine_requires_auth(client, db):
    response = client.get(URL)

    assert response.status_code == 401
    assert response.json()["code"] == 40101
    db.execute.assert_not_called()


def test_feedback_mine_default_pagination(researcher, db):
    mock_feedback_list(
        db,
        total=2,
        rows=[
            make_feedback("fb_002"),
            make_feedback("fb_001"),
        ],
    )

    response = researcher.get(URL)

    assert response.status_code == 200, response.text

    data = response.json()["data"]

    assert len(data["items"]) == 2
    assert data["pagination"] == {
        "page": 1,
        "page_size": 20,
        "total": 2,
        "total_pages": 1,
    }

    params = db.execute.call_args.args[1]

    assert params["user_id"] == RESEARCHER["user_id"]
    assert params["limit"] == 20
    assert params["offset"] == 0


def test_feedback_mine_custom_pagination(researcher, db):
    mock_feedback_list(
        db,
        total=45,
        rows=[make_feedback("fb_021")],
    )

    response = researcher.get(
        URL,
        params={"page": 3, "page_size": 10},
    )

    assert response.status_code == 200

    pagination = response.json()["data"]["pagination"]

    assert pagination["page"] == 3
    assert pagination["page_size"] == 10
    assert pagination["total"] == 45
    assert pagination["total_pages"] == 5

    params = db.execute.call_args.args[1]

    assert params["limit"] == 10
    assert params["offset"] == 20


def test_feedback_mine_empty_result(researcher, db):
    mock_feedback_list(db, total=0, rows=[])

    response = researcher.get(URL)

    assert response.status_code == 200
    assert response.json()["data"] == {
        "items": [],
        "pagination": {
            "page": 1,
            "page_size": 20,
            "total": 0,
            "total_pages": 0,
        },
    }


def test_feedback_mine_filters_current_user(researcher, db):
    mock_feedback_list(
        db,
        total=1,
        rows=[make_feedback("fb_001")],
    )

    response = researcher.get(URL)

    assert response.status_code == 200

    for call in db.execute.call_args_list:
        sql = str(call.args[0])
        params = call.args[1]

        assert "user_id = :user_id" in sql
        assert params["user_id"] == RESEARCHER["user_id"]


def test_feedback_mine_ordering(researcher, db):
    mock_feedback_list(
        db,
        total=1,
        rows=[make_feedback("fb_001")],
    )

    response = researcher.get(URL)

    assert response.status_code == 200

    sql = str(db.execute.call_args.args[0])

    assert "ORDER BY updated_at DESC" in sql
    assert "feedback_id" in sql


@pytest.mark.parametrize(
    "params",
    [
        {"page": 0},
        {"page": -1},
        {"page": "invalid"},
        {"page_size": 0},
        {"page_size": -1},
        {"page_size": 101},
        {"page_size": "invalid"},
    ],
)
def test_feedback_mine_invalid_pagination(
    researcher, db, params
):
    response = researcher.get(URL, params=params)

    assert response.status_code == 422
    assert response.json()["code"] == 42201
    db.execute.assert_not_called()


def test_feedback_mine_is_read_only(researcher, db):
    mock_feedback_list(
        db,
        total=1,
        rows=[make_feedback("fb_001")],
    )

    response = researcher.get(URL)

    assert response.status_code == 200
    assert db.execute.call_count == 2
    db.commit.assert_not_called()
    db.rollback.assert_not_called()
