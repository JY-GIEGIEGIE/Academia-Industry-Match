# ============================================================
# S-19 管理员任务运行监控接口测试
#
# 功能说明：
# 1. 验证管理员任务监控路由注册
# 2. 验证未认证用户返回 401 / 40101
# 3. 验证非管理员返回 403 / 40301
# 4. 验证管理员可查看全局任务记录
# 5. 验证 running/partial/failed 状态筛选
# 6. 验证默认筛选排除 success
# 7. 验证分页参数及数量统计
# 8. 验证关联 match_dispatch 投递状态
# 9. 验证旧任务缺少投递记录时正常返回
# 10. 验证错误摘要脱敏，不泄露内部异常内容
# 11. 验证非法状态及分页参数返回 422
# 12. 验证接口只读，不修改数据库
#
# 测试方式：pytest + FastAPI TestClient + MagicMock
# 测试文件：tests/test_admin_pipeline_runs.py
# ============================================================

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from backend.main import app
from tests.conftest import ENTERPRISE, RESEARCHER


URL = "/api/v1/admin/pipeline-runs"

ADMIN = {
    "user_id": "user_admin_demo",
    "username": "admin_demo",
    "role": "admin",
    "display_name": "管理员",
}

NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)


@pytest.fixture
def admin(client, login_as):
    login_as(ADMIN)
    return client


def sample_run(
    *,
    status="failed",
    dispatch_status="submitted",
    has_dispatch_error=False,
):
    return {
        "run_id": "run_test",
        "stage": "match",
        "status": status,
        "started_at": NOW,
        "finished_at": NOW,
        "object_type": "achievement",
        "object_id": "ach_test",
        "dispatch_status": dispatch_status,
        "attempt_count": 1,
        "has_dispatch_error": has_dispatch_error,
    }


def mock_runs(db, total=0, rows=None):
    count = MagicMock()
    count.scalar_one.return_value = total

    records = MagicMock()
    records.mappings.return_value.all.return_value = (
        rows if rows is not None else []
    )

    db.execute.side_effect = [count, records]


def test_admin_pipeline_route_registered():
    assert "get" in app.openapi()["paths"][URL]


def test_admin_pipeline_requires_auth(client, db):
    response = client.get(URL)

    assert response.status_code == 401
    assert response.json()["code"] == 40101
    db.execute.assert_not_called()


@pytest.mark.parametrize("user", [RESEARCHER, ENTERPRISE])
def test_admin_pipeline_forbids_non_admin(
    client, login_as, db, user
):
    login_as(user)

    response = client.get(URL)

    assert response.status_code == 403
    assert response.json()["code"] == 40301
    db.execute.assert_not_called()


def test_admin_pipeline_default_filter(admin, db):
    mock_runs(
        db,
        total=1,
        rows=[sample_run()],
    )

    response = admin.get(URL)

    assert response.status_code == 200, response.text

    sql = str(db.execute.call_args_list[0].args[0])

    assert (
        "p.status IN ('running', 'partial', 'failed')"
        in sql
    )

    data = response.json()["data"]

    assert len(data["items"]) == 1
    assert data["pagination"]["total"] == 1


@pytest.mark.parametrize(
    "status",
    ["running", "partial", "failed"],
)
def test_admin_pipeline_status_filter(admin, db, status):
    mock_runs(db)

    response = admin.get(
        URL,
        params={"status": status},
    )

    assert response.status_code == 200

    for call in db.execute.call_args_list:
        sql = str(call.args[0])
        params = call.args[1]

        assert "p.status = :status" in sql
        assert params["status"] == status


def test_admin_pipeline_pagination(admin, db):
    mock_runs(db, total=47)

    response = admin.get(
        URL,
        params={
            "page": 3,
            "page_size": 10,
        },
    )

    assert response.status_code == 200

    assert response.json()["data"]["pagination"] == {
        "page": 3,
        "page_size": 10,
        "total": 47,
        "total_pages": 5,
    }

    params = db.execute.call_args_list[1].args[1]

    assert params["limit"] == 10
    assert params["offset"] == 20


def test_admin_pipeline_failed_run(admin, db):
    mock_runs(
        db,
        total=1,
        rows=[sample_run(status="failed")],
    )

    response = admin.get(URL)

    assert response.status_code == 200

    item = response.json()["data"]["items"][0]

    assert item["status"] == "failed"
    assert item["stage"] == "match"
    assert item["dispatch_status"] == "submitted"
    assert item["error_summary"] == "Pipeline execution failed"


def test_admin_pipeline_dispatch_failure(admin, db):
    mock_runs(
        db,
        total=1,
        rows=[
            sample_run(
                status="failed",
                dispatch_status="retryable",
                has_dispatch_error=True,
            )
        ],
    )

    response = admin.get(URL)

    assert response.status_code == 200

    item = response.json()["data"]["items"][0]

    assert (
        item["error_summary"]
        == "Matching task submission failed"
    )


def test_admin_pipeline_running_has_no_error(admin, db):
    mock_runs(
        db,
        total=1,
        rows=[sample_run(status="running")],
    )

    response = admin.get(URL)

    assert response.status_code == 200
    assert (
        response.json()["data"]["items"][0]["error_summary"]
        is None
    )


def test_admin_pipeline_without_dispatch(admin, db):
    row = sample_run(status="partial")
    row.update({
        "object_type": None,
        "object_id": None,
        "dispatch_status": None,
        "attempt_count": None,
        "has_dispatch_error": False,
    })

    mock_runs(db, total=1, rows=[row])

    response = admin.get(URL)

    assert response.status_code == 200

    item = response.json()["data"]["items"][0]

    assert item["object_type"] is None
    assert item["dispatch_status"] is None
    assert item["error_summary"] == "Pipeline completed partially"


def test_admin_pipeline_error_is_sanitized(admin, db):
    mock_runs(
        db,
        total=1,
        rows=[
            sample_run(
                status="failed",
                has_dispatch_error=True,
            )
        ],
    )

    response = admin.get(URL)

    assert response.status_code == 200

    item = response.json()["data"]["items"][0]

    assert "has_dispatch_error" not in item
    assert "config" not in item
    assert "log_path" not in item
    assert "last_error" not in item

    sql = str(db.execute.call_args_list[1].args[0])

    # Sensitive raw error details must not be selected.
    assert "d.last_error AS" not in sql
    assert "p.config" not in sql
    assert "p.log_path" not in sql


@pytest.mark.parametrize(
    "params",
    [
        {"status": "success"},
        {"status": "invalid"},
        {"page": 0},
        {"page_size": 0},
        {"page_size": 101},
    ],
)
def test_admin_pipeline_invalid_params(admin, db, params):
    response = admin.get(URL, params=params)

    assert response.status_code == 422
    assert response.json()["code"] == 42201

    db.execute.assert_not_called()


def test_admin_pipeline_is_read_only(admin, db):
    mock_runs(db)

    response = admin.get(URL)

    assert response.status_code == 200
    assert db.execute.call_count == 2

    db.commit.assert_not_called()
    db.rollback.assert_not_called()
