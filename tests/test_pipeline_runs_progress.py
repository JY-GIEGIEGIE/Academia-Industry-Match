
# ============================================================
# S-19 匹配任务进度查询测试
#
# 功能说明：
# 1. 验证进度字段正确返回
# 2. 成功任务进度为 100
# 3. 旧任务缺少进度字段时兼容
# 4. 无效进度值安全处理
# 5. 不存在的任务返回 404；Worker 侧进度写入不在本文件测试范围
# ============================================================

from datetime import datetime, timezone

import pytest

from tests.conftest import RESEARCHER


@pytest.fixture
def authenticated_client(client, login_as):
    login_as(RESEARCHER)
    return client


def mock_pipeline_run(db, *, status="running", config=None):
    now = datetime.now(timezone.utc)

    db.execute.return_value.mappings.return_value.first.return_value = {
        "run_id": "run_test",
        "stage": "match",
        "status": status,
        "started_at": now,
        "finished_at": now if status == "success" else None,
        "config": config if config is not None else {},
    }


def test_pipeline_run_returns_progress(authenticated_client, db):
    mock_pipeline_run(
        db,
        config={
            "step": "matching",
            "progress": 40,
            "step_message": "Computing match scores",
        },
    )

    response = authenticated_client.get(
        "/api/v1/pipeline-runs/run_test"
    )

    assert response.status_code == 200
    data = response.json()["data"]

    assert data["step"] == "matching"
    assert data["progress"] == 40
    assert data["step_message"] == "Computing match scores"


def test_successful_run_is_complete(authenticated_client, db):
    mock_pipeline_run(db, status="success")

    response = authenticated_client.get(
        "/api/v1/pipeline-runs/run_test"
    )

    assert response.status_code == 200
    data = response.json()["data"]

    assert data["progress"] == 100
    assert data["step"] == "completed"


def test_legacy_run_without_progress(authenticated_client, db):
    mock_pipeline_run(db, config={})

    response = authenticated_client.get(
        "/api/v1/pipeline-runs/run_test"
    )

    assert response.status_code == 200
    data = response.json()["data"]

    assert data["step"] is None
    assert data["progress"] is None
    assert data["step_message"] is None


@pytest.mark.parametrize(
    "invalid_progress",
    [-1, 101, "50", True, None],
)
def test_invalid_progress_is_ignored(
    authenticated_client, db, invalid_progress
):
    mock_pipeline_run(
        db,
        config={
            "step": "matching",
            "progress": invalid_progress,
        },
    )

    response = authenticated_client.get(
        "/api/v1/pipeline-runs/run_test"
    )

    assert response.status_code == 200
    assert response.json()["data"]["progress"] is None


def test_pipeline_run_not_found(authenticated_client, db):
    db.execute.return_value.mappings.return_value.first.return_value = None

    response = authenticated_client.get(
        "/api/v1/pipeline-runs/missing_run"
    )

    assert response.status_code == 404
    assert response.json()["code"] == 40401
