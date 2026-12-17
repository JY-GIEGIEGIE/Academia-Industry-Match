# ============================================================
# S-19 管理员成果审核队列接口测试
#
# 功能说明：
# 1. 验证 GET /admin/review-queue 路由注册
# 2. 验证未认证用户返回 401 / 40101
# 3. 验证非管理员返回 403 / 40301
# 4. 验证管理员可以查询审核队列
# 5. 验证默认 needs_review 状态筛选
# 6. 验证 pending/approved/rejected 状态筛选
# 7. 验证分页参数与 OFFSET 计算
# 8. 验证审核信息与留痕字段正常返回
# 9. 验证非法审核状态及分页参数返回 422
# 10. 验证查询只读，不修改数据库
#
# 测试方式：pytest + FastAPI TestClient + MagicMock
# 测试文件：tests/test_admin_review_queue.py
# ============================================================

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from backend.main import app
from tests.conftest import RESEARCHER, ENTERPRISE


URL = "/api/v1/admin/review-queue"

ADMIN = {
    "user_id": "user_admin_demo",
    "username": "admin_demo",
    "role": "admin",
    "display_name": "管理员",
}

NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)


def mock_queue(db, total=0, rows=None):
    count_result = MagicMock()
    count_result.scalar_one.return_value = total

    list_result = MagicMock()
    list_result.mappings.return_value.all.return_value = (
        rows if rows is not None else []
    )

    db.execute.side_effect = [
        count_result,
        list_result,
    ]


def sample_item(status="needs_review"):
    return {
        "achievement_id": "ach_test",
        "title_original": "Test achievement",
        "source": "manual",
        "publication_year": 2026,
        "review_status": status,
        "publisher_user_id": "user_research_demo",
        "published_at": NOW,
        "reviewed_by": None,
        "reviewed_at": None,
        "review_note": None,
        "primary_tech_field": "ai",
        "trl": 5,
    }


@pytest.fixture
def admin(client, login_as):
    login_as(ADMIN)
    return client


def test_review_queue_route_exists():
    assert "get" in app.openapi()["paths"][URL]


def test_review_queue_requires_auth(client, db):
    response = client.get(URL)

    assert response.status_code == 401
    assert response.json()["code"] == 40101
    db.execute.assert_not_called()


@pytest.mark.parametrize("user", [RESEARCHER, ENTERPRISE])
def test_review_queue_forbids_non_admin(
    client, login_as, db, user
):
    login_as(user)

    response = client.get(URL)

    assert response.status_code == 403
    assert response.json()["code"] == 40301
    db.execute.assert_not_called()


def test_review_queue_default_filter(admin, db):
    mock_queue(
        db,
        total=1,
        rows=[sample_item()],
    )

    response = admin.get(URL)

    assert response.status_code == 200, response.text

    data = response.json()["data"]

    assert len(data["items"]) == 1
    assert data["items"][0]["review_status"] == "needs_review"
    assert data["items"][0]["primary_tech_field"] == "ai"
    assert data["items"][0]["trl"] == 5
    assert data["pagination"]["total"] == 1
    params = db.execute.call_args_list[0].args[1]

    assert params["review_status"] == "needs_review"


@pytest.mark.parametrize(
    "status",
    ["needs_review", "pending", "approved", "rejected"],
)
def test_review_queue_status_filter(admin, db, status):
    mock_queue(db, total=0)

    response = admin.get(
        URL,
        params={"review_status": status},
    )

    assert response.status_code == 200

    for call in db.execute.call_args_list:
        sql = str(call.args[0])
        params = call.args[1]

        assert "a.review_status = :review_status" in sql
        assert params["review_status"] == status


def test_review_queue_pagination(admin, db):
    mock_queue(db, total=45)

    response = admin.get(
        URL,
        params={
            "page": 3,
            "page_size": 10,
        },
    )

    assert response.status_code == 200

    pagination = response.json()["data"]["pagination"]

    assert pagination == {
        "page": 3,
        "page_size": 10,
        "total": 45,
        "total_pages": 5,
    }

    params = db.execute.call_args_list[1].args[1]

    assert params["limit"] == 10
    assert params["offset"] == 20


def test_review_queue_empty(admin, db):
    mock_queue(db, total=0)

    response = admin.get(URL)

    assert response.status_code == 200
    assert response.json()["data"]["items"] == []


@pytest.mark.parametrize(
    "params",
    [
        {"review_status": "invalid"},
        {"page": 0},
        {"page_size": 0},
        {"page_size": 101},
    ],
)
def test_review_queue_invalid_params(admin, db, params):
    response = admin.get(URL, params=params)

    assert response.status_code == 422
    assert response.json()["code"] == 42201
    db.execute.assert_not_called()


def test_review_queue_is_read_only(admin, db):
    mock_queue(db, total=0)

    response = admin.get(URL)

    assert response.status_code == 200
    assert db.execute.call_count == 2

    db.commit.assert_not_called()
    db.rollback.assert_not_called()


def test_review_queue_missing_tech_field_and_trl(admin, db):
    item = sample_item()
    item["primary_tech_field"] = None
    item["trl"] = None

    mock_queue(db, total=1, rows=[item])

    response = admin.get(URL)

    assert response.status_code == 200

    data = response.json()["data"]["items"][0]

    assert data["primary_tech_field"] is None
    assert data["trl"] is None
