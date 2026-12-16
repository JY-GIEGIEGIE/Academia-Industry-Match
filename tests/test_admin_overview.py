# ============================================================
# S-19 管理员总览统计接口测试
#
# 功能说明：
# 1. 验证 GET /admin/overview 路由注册
# 2. 验证未认证用户返回 401 / 40101
# 3. 验证非管理员返回 403 / 40301
# 4. 验证管理员可查询全局总览统计
# 5. 验证成果总数及 needs_review 数量
# 6. 验证需求与匹配结果总数
# 7. 验证合作意向四种状态统计
# 8. 验证匹配反馈三种评价统计
# 9. 验证近 24 小时任务状态分布
# 10. 验证无业务数据时全部统计为零
# 11. 验证单次 SQL 查询且不修改数据库
#
# 测试方式：pytest + FastAPI TestClient + MagicMock
# 测试文件：tests/test_admin_overview.py
# ============================================================

from unittest.mock import MagicMock

import pytest

from backend.main import app
from tests.conftest import ENTERPRISE, RESEARCHER


URL = "/api/v1/admin/overview"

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


def overview_row(
    achievements=500,
    needs_review=61,
    demands=120,
    matches=1800,
):
    return {
        "total_achievements": achievements,
        "needs_review_count": needs_review,
        "total_demands": demands,
        "total_matches": matches,
        "intent_status_counts": {
            "expressed": 15,
            "confirmed": 8,
            "declined": 3,
            "closed": 2,
        },
        "feedback_rating_counts": {
            "useful": 30,
            "neutral": 12,
            "irrelevant": 5,
        },
        "pipeline_runs_24h": {
            "running": 2,
            "success": 18,
            "partial": 1,
            "failed": 3,
        },
    }


def mock_overview(db, row):
    db.execute.return_value.mappings.return_value.one.return_value = row


def test_overview_route_registered():
    assert "get" in app.openapi()["paths"][URL]


def test_overview_requires_authentication(client, db):
    response = client.get(URL)

    assert response.status_code == 401
    assert response.json()["code"] == 40101
    db.execute.assert_not_called()


@pytest.mark.parametrize("user", [RESEARCHER, ENTERPRISE])
def test_overview_forbids_non_admin(
    client, login_as, db, user
):
    login_as(user)

    response = client.get(URL)

    assert response.status_code == 403
    assert response.json()["code"] == 40301
    db.execute.assert_not_called()


def test_overview_success(admin, db):
    mock_overview(db, overview_row())

    response = admin.get(URL)

    assert response.status_code == 200, response.text

    body = response.json()

    assert body["code"] == 0
    assert body["message"] == "success"

    data = body["data"]

    assert data["total_achievements"] == 500
    assert data["needs_review_count"] == 61
    assert data["total_demands"] == 120
    assert data["total_matches"] == 1800

    assert data["intent_status_counts"] == {
        "expressed": 15,
        "confirmed": 8,
        "declined": 3,
        "closed": 2,
    }

    assert data["feedback_rating_counts"] == {
        "useful": 30,
        "neutral": 12,
        "irrelevant": 5,
    }

    assert data["pipeline_runs_24h"] == {
        "running": 2,
        "success": 18,
        "partial": 1,
        "failed": 3,
    }


def test_overview_empty_database(admin, db):
    empty = {
        "total_achievements": 0,
        "needs_review_count": 0,
        "total_demands": 0,
        "total_matches": 0,
        "intent_status_counts": {
            "expressed": 0,
            "confirmed": 0,
            "declined": 0,
            "closed": 0,
        },
        "feedback_rating_counts": {
            "useful": 0,
            "neutral": 0,
            "irrelevant": 0,
        },
        "pipeline_runs_24h": {
            "running": 0,
            "success": 0,
            "partial": 0,
            "failed": 0,
        },
    }

    mock_overview(db, empty)

    response = admin.get(URL)

    assert response.status_code == 200
    assert response.json()["data"] == empty


def test_overview_sql_statistics(admin, db):
    mock_overview(db, overview_row())

    response = admin.get(URL)

    assert response.status_code == 200

    sql = str(db.execute.call_args.args[0])

    # 所有统计均来自对应数据库表
    assert "FROM achievement" in sql
    assert "FROM demand" in sql
    assert "FROM match_score" in sql
    assert "FROM intent" in sql
    assert "FROM match_feedback" in sql
    assert "FROM pipeline_run" in sql

    # 审核队列统计
    assert "review_status = 'needs_review'" in sql

    # 任务统计限制为近 24 小时
    assert "INTERVAL '24 hours'" in sql
    assert "started_at >=" in sql

    # 各状态统计
    for status in (
        "expressed",
        "confirmed",
        "declined",
        "closed",
        "useful",
        "neutral",
        "irrelevant",
        "running",
        "success",
        "partial",
        "failed",
    ):
        assert f"'{status}'" in sql


def test_overview_is_read_only(admin, db):
    mock_overview(db, overview_row())

    response = admin.get(URL)

    assert response.status_code == 200

    db.execute.assert_called_once()
    db.commit.assert_not_called()
    db.rollback.assert_not_called()


def test_overview_response_excludes_sensitive_fields(admin, db):
    mock_overview(db, overview_row())

    response = admin.get(URL)

    assert response.status_code == 200

    data = response.json()["data"]

    assert "password_hash" not in data
    assert "contact_email" not in data
    assert "contact_phone" not in data
    assert "last_error" not in data
