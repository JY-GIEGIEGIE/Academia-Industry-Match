# ============================================================
# 匹配任务状态查询与投递恢复 API（v0.3.0 / S-19）
#
# 功能说明：
# 1. 根据 run_id 查询已开始执行的匹配任务状态与开始/完成时间
# 2. 从 pipeline_run.config 读取 step、progress（0–100）和 step_message
# 3. 兼容缺少进度字段的旧记录；成功状态的进度对外显示为 100
# 4. 通过 JWT 认证限制访问，不向前端暴露内部配置和日志
# 5. 支持原发布者重试投递失败或超时卡住、尚未启动的匹配任务
# 6. 注意：此模块仅读取进度，Worker 侧需负责实际进度写入
#
# 数据来源：pipeline_run、match_dispatch、achievement、demand
# 接口：
#   GET  /api/v1/pipeline-runs/{run_id}
#   POST /api/v1/pipeline-runs/{run_id}/retry
# ============================================================

from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.auth import get_current_user
from backend.database import get_db
from backend.services.match_dispatch import STALE_SUBMITTING_SECONDS, submit_matching_job

router = APIRouter(
    prefix="/api/v1/pipeline-runs",
    tags=["Pipeline Runs"],
)


class PipelineRunData(BaseModel):
    run_id: str
    stage: str
    status: Literal["running", "success", "partial", "failed"]
    started_at: datetime | None
    finished_at: datetime | None

    # S-19: Matching progress information
    step: str | None = None
    progress: int | None = Field(default=None, ge=0, le=100)
    step_message: str | None = None


class PipelineRunResponse(BaseModel):
    code: int = 0
    message: str = "success"
    data: PipelineRunData

class PipelineRetryData(BaseModel):
    run_id: str
    dispatch_status: str


class PipelineRetryResponse(BaseModel):
    code: int = 0
    message: str = "success"
    data: PipelineRetryData

@router.get(
    "/{run_id}",
    response_model=PipelineRunResponse,
)

def get_pipeline_run(
    run_id: str,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    row = db.execute(
        text("""
            SELECT
                run_id,
                stage,
                status,
                started_at,
                finished_at,
                config
            FROM pipeline_run
            WHERE run_id = :run_id
        """),
        {"run_id": run_id},
    ).mappings().first()

    if row is None:
        raise HTTPException(
            status_code=404,
            detail="Pipeline run not found",
        )

    data = dict(row)
    config = data.pop("config", {}) or {}

    if not isinstance(config, dict):
        config = {}

    progress = config.get("progress")

    # Validate the stored progress value
    if type(progress) is not int or not 0 <= progress <= 100:
        progress = None

    step = config.get("step")
    if not isinstance(step, str) or not step.strip():
        step = None

    step_message = config.get("step_message")
    if not isinstance(step_message, str) or not step_message.strip():
        step_message = None

    # A successful run is always complete.
    if data["status"] == "success":
        progress = 100
        step = step or "completed"
        step_message = step_message or "Matching completed"

    data["step"] = step
    data["progress"] = progress
    data["step_message"] = step_message

    return {
        "code": 0,
        "message": "success",
        "data": data,
    }


@router.post(
    "/{run_id}/retry",
    response_model=PipelineRetryResponse,
    status_code=202,
    summary="Retry failed matching task submission",
)
def retry_pipeline_run(
    run_id: str,
    db: Session = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    # 1. 查询持久化投递记录。
    row = db.execute(
        text("""
            SELECT
                run_id,
                object_type,
                object_id,
                publisher_user_id,
                dispatch_status,
                claimed_at
            FROM match_dispatch
            WHERE run_id = :run_id
        """),
        {"run_id": run_id},
    ).mappings().first()

    if row is None:
        raise HTTPException(
            status_code=404,
            detail="Matching dispatch job not found",
        )

    # 2. 只允许原发布者重试。
    if row["publisher_user_id"] != user["user_id"]:
        raise HTTPException(
            status_code=403,
            detail="Only the original publisher can retry matching",
        )

    expected_role = (
        "researcher"
        if row["object_type"] == "achievement"
        else "enterprise"
    )

    if user["role"] != expected_role:
        raise HTTPException(
            status_code=403,
            detail="Invalid user role for matching retry",
        )

    # 3. 校验发布归属仍然有效。
    if row["object_type"] == "achievement":
        table = "achievement"
        id_column = "achievement_id"
    elif row["object_type"] == "demand":
        table = "demand"
        id_column = "demand_id"
    else:
        raise HTTPException(
            status_code=409,
            detail="Invalid matching job type",
        )

    owner = db.execute(
        text(f"""
            SELECT publisher_user_id
            FROM {table}
            WHERE {id_column} = :object_id
        """),
        {"object_id": row["object_id"]},
    ).scalar_one_or_none()

    if owner != user["user_id"]:
        raise HTTPException(
            status_code=403,
            detail="Publication ownership does not match",
        )

    # 4. 已进入 worker 的任务不能再直接入队。
    existing_run = db.execute(
        text("""
            SELECT status
            FROM pipeline_run
            WHERE run_id = :run_id
        """),
        {"run_id": run_id},
    ).scalar_one_or_none()

    if existing_run is not None:
        raise HTTPException(
            status_code=409,
            detail="Matching task already started",
        )

    # 5. 接受 retryable，或超过 stale 阈值的 submitting（前一进程中断）。
    stale_submitting = (
        row["dispatch_status"] == "submitting"
        and row["claimed_at"] is not None
        and (datetime.now(timezone.utc) - row["claimed_at"]).total_seconds()
        >= STALE_SUBMITTING_SECONDS
    )
    if row["dispatch_status"] != "retryable" and not stale_submitting:
        raise HTTPException(
            status_code=409,
            detail="Matching job is not retryable",
        )

    # 6. 原子认领并复用 run_id 投递。
    submit_matching_job(db, run_id)

    return {
        "code": 0,
        "message": "success",
        "data": {
            "run_id": run_id,
            "dispatch_status": "submitted",
        },
    }
