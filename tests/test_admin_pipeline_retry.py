# ============================================================
# S-19 管理员任务重试 API 测试
#
# 功能说明：
# 1. 验证管理员权限控制（401/403）
# 2. 验证不存在任务返回 404
# 3. 验证 running/success 不允许重试
# 4. 验证 failed/partial 可以创建新任务
# 5. 验证新 run_id 与原任务不同
# 6. 验证新投递继承原始对象和发布者
# 7. 验证调用匹配服务时正确传递 retry_of
# 8. 验证原始 pipeline_run 不被覆盖
# 9. 验证数据库异常回滚
#
# 测试方式：pytest + FastAPI TestClient + MagicMock
# ============================================================

from unittest.mock import MagicMock

import pytest

from backend.main import app
from backend.routers import admin as admin_module
from tests.conftest import RESEARCHER, ENTERPRISE


URL = "/api/v1/admin/pipeline-runs/run_original/retry"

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


def setup_db(db, status="failed", exists=True, dispatch=True):
    def execute(query, params=None):
        sql = str(query)
        result = MagicMock()

        if "FROM pipeline_run" in sql:
            result.mappings.return_value.first.return_value = (
                {"run_id": "run_original", "status": status}
                if exists else None
            )

        elif "FROM match_dispatch" in sql:
            result.mappings.return_value.first.return_value = (
                {
                    "object_type": "achievement",
                    "object_id": "ach_test",
                    "publisher_user_id": RESEARCHER["user_id"],
                }
                if dispatch else None
            )

        return result

    db.execute.side_effect = execute


def test_route_registered():
    path = "/api/v1/admin/pipeline-runs/{run_id}/retry"
    assert "post" in app.openapi()["paths"][path]


def test_requires_authentication(client, db):
    response = client.post(URL)
    assert response.status_code == 401
    assert response.json()["code"] == 40101
    db.execute.assert_not_called()


@pytest.mark.parametrize("user", [RESEARCHER, ENTERPRISE])
def test_requires_admin(client, login_as, db, user):
    login_as(user)
    response = client.post(URL)

    assert response.status_code == 403
    assert response.json()["code"] == 40301
    db.execute.assert_not_called()


def test_missing_run(admin, db):
    setup_db(db, exists=False)
    response = admin.post(URL)

    assert response.status_code == 404
    assert response.json()["code"] == 40401
    db.commit.assert_not_called()


@pytest.mark.parametrize("status", ["running", "success"])
def test_invalid_run_state(admin, db, status):
    setup_db(db, status=status)
    response = admin.post(URL)

    assert response.status_code == 409
    assert response.json()["code"] == 40901
    db.commit.assert_not_called()


@pytest.mark.parametrize("status", ["failed", "partial"])
def test_retry_success(admin, db, monkeypatch, status):
    setup_db(db, status=status)

    submit = MagicMock()
    monkeypatch.setattr(
        admin_module, "submit_matching_job", submit
    )

    response = admin.post(URL)

    assert response.status_code == 202, response.text

    data = response.json()["data"]
    new_run_id = data["new_run_id"]

    assert data["original_run_id"] == "run_original"
    assert new_run_id.startswith("run_")
    assert new_run_id != "run_original"
    assert data["dispatch_status"] == "submitted"

    insert_call = db.execute.call_args_list[2]
    sql = str(insert_call.args[0])
    params = insert_call.args[1]

    assert "INSERT INTO match_dispatch" in sql
    assert params["new_run_id"] == new_run_id
    assert params["object_id"] == "ach_test"
    assert params["publisher_user_id"] == RESEARCHER["user_id"]

    submit.assert_called_once_with(
        db,
        new_run_id,
        retry_of="run_original",
    )

    # Original execution records must not be overwritten.
    all_sql = "\n".join(
        str(call.args[0])
        for call in db.execute.call_args_list
    )
    assert "UPDATE pipeline_run" not in all_sql
    assert "DELETE FROM pipeline_run" not in all_sql

    db.commit.assert_called_once()


def test_missing_dispatch(admin, db):
    setup_db(db, dispatch=False)
    response = admin.post(URL)

    assert response.status_code == 409
    assert response.json()["code"] == 40901


def test_database_failure_rolls_back(admin, db):
    db.execute.side_effect = RuntimeError("Database failure")

    with pytest.raises(RuntimeError, match="Database failure"):
        admin.post(URL)

    db.rollback.assert_called_once()
    db.commit.assert_not_called()
