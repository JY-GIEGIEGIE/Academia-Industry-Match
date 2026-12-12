
# ============================================================
# S-19 匹配任务进度查询测试
#
# 功能说明：
# 1. 验证进度字段正确返回
# 2. 已初始化的成功任务返回 done / 100
# 3. 未初始化的历史任务（包括 success）返回三项 null
# 4. 无效进度值安全处理
# 5. 不存在的任务返回 404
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


def test_successful_initialized_run_is_done(authenticated_client, db):
    mock_pipeline_run(
        db,
        status="success",
        config={
            "step": "matching",
            "progress": 80,
            "step_message": "Matching completed",
        },
    )

    response = authenticated_client.get(
        "/api/v1/pipeline-runs/run_test"
    )

    assert response.status_code == 200
    data = response.json()["data"]

    assert data["progress"] == 100
    assert data["step"] == "done"
    assert data["step_message"] == "Matching completed"


def test_legacy_successful_run_without_progress_returns_nulls(
    authenticated_client, db
):
    mock_pipeline_run(db, status="success", config={})

    response = authenticated_client.get(
        "/api/v1/pipeline-runs/run_test"
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["step"] is None
    assert data["progress"] is None
    assert data["step_message"] is None


def test_successful_run_with_only_step_initialized(authenticated_client, db):
    mock_pipeline_run(db, status="success", config={"step": "matching"})

    response = authenticated_client.get(
        "/api/v1/pipeline-runs/run_test"
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["step"] == "done"
    assert data["progress"] == 100
    assert data["step_message"] == "Matching completed"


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


def test_legacy_success_with_unrelated_config_returns_nulls(
    authenticated_client, db
):
    mock_pipeline_run(
        db, status="success", config={"object_type": "achievement"}
    )
    response = authenticated_client.get("/api/v1/pipeline-runs/run_test")
    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["step"], data["progress"], data["step_message"]) == (
        None, None, None
    )


def test_progress_metadata_is_not_exposed_in_config(
    authenticated_client, db
):
    mock_pipeline_run(
        db, config={"step": "matching", "progress": 20, "private_key": "secret"}
    )
    response = authenticated_client.get("/api/v1/pipeline-runs/run_test")
    assert response.status_code == 200
    assert "config" not in response.json()["data"]
    assert "private_key" not in response.text
