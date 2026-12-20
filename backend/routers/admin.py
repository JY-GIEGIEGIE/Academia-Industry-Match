# ============================================================
# S-19 管理员审核与运维 API（v0.3.0）
#
# 功能说明：
# 1. 为管理员提供科研成果审核队列查询
# 2. 支持审核状态筛选与分页
# 3. 返回成果审核状态、发布信息及审核留痕
# 4. 通过 require_role("admin") 限制访问权限
# 5. 使用统一 API 响应格式
# 6. 支持管理员审核成果并记录审核人、审核时间及备注
# 7. 支持人工修正主技术领域与 TRL，保留原有抽取信息
# 8. 仅在匹配关键字段实际变化时标记旧结果失效并触发重算
# 9. 汇总全局成果、需求、匹配、意向及反馈统计
# 10. 统计最近 24 小时任务运行状态分布
# 11. 支持管理员按运行状态分页查看全局任务
# 12. 关联匹配任务投递信息并返回脱敏错误摘要
# 13. 保留历史任务查询兼容性，不暴露内部日志及配置
# 14. 支持管理员对 failed/partial 任务派生新 run_id 重试
# 15. 通过共享投递服务传递 retry_of，保留任务溯源
# 16. 返回 Reranker 开关、模型身份、版本与文件可用性
# 17. 读取可用的离线评测摘要，预留反馈重训对比字段
# 18. 不向管理员接口暴露内部绝对路径和敏感配置
#
# 数据来源：achievement
# 接口：
#   GET /api/v1/admin/review-queue
#   POST /api/v1/admin/achievements/{achievement_id}/review
#   GET /api/v1/admin/overview
#   GET /api/v1/admin/pipeline-runs
#   POST /api/v1/admin/pipeline-runs/{run_id}/retry
#   GET /api/v1/admin/reranker/status
# ============================================================


import json
import math
import os
from pathlib import Path
from datetime import datetime
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Query, HTTPException
from pydantic import BaseModel, Field, ConfigDict
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.auth import require_role
from backend.database import get_db
from backend.routers.publishing import (
    insert_match_dispatch,
    _save_achievement_extraction,
)
from backend.routers.taxonomy import DIMENSIONS
from backend.services.match_dispatch import submit_matching_job
from backend.services.reranker import reranker_info


router = APIRouter(
    prefix="/api/v1/admin",
    tags=["Admin"],
    dependencies=[Depends(require_role("admin"))],
)


ReviewStatus = Literal[
    "needs_review",
    "pending",
    "approved",
    "rejected",
]


class ReviewQueueItem(BaseModel):
    achievement_id: str
    title_original: str
    source: str
    publication_year: int
    review_status: ReviewStatus
    publisher_user_id: str | None = None
    published_at: datetime | None = None
    reviewed_by: str | None = None
    reviewed_at: datetime | None = None
    review_note: str | None = None
    primary_tech_field: str | None = None
    trl: int | None = None


class Pagination(BaseModel):
    page: int
    page_size: int
    total: int
    total_pages: int


class ReviewQueueData(BaseModel):
    items: list[ReviewQueueItem]
    pagination: Pagination


class ReviewQueueResponse(BaseModel):
    code: Literal[0] = 0
    message: str = "success"
    data: ReviewQueueData


# ---------- S-19: Achievement review schemas ----------

class AchievementReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    review_status: Literal["approved", "rejected"]

    primary_tech_field: str | None = Field(
        default=None,
        min_length=1,
    )
    trl: int | None = Field(
        default=None,
        ge=1,
        le=9,
    )
    review_note: str | None = Field(
        default=None,
        max_length=500,
    )


class AchievementReviewData(BaseModel):
    achievement_id: str
    review_status: Literal["approved", "rejected"]
    reviewed_by: str
    reviewed_at: datetime
    review_note: str | None = None
    primary_tech_field: str | None = None
    trl: int | None = None
    run_id: str | None = None


class AchievementReviewResponse(BaseModel):
    code: Literal[0] = 0
    message: str = "success"
    data: AchievementReviewData


# ============================================================
# S-19: Administrator overview response models
# ============================================================

class IntentStatusCounts(BaseModel):
    expressed: int = 0
    confirmed: int = 0
    declined: int = 0
    closed: int = 0


class FeedbackRatingCounts(BaseModel):
    useful: int = 0
    neutral: int = 0
    irrelevant: int = 0


class PipelineStatusCounts(BaseModel):
    running: int = 0
    success: int = 0
    partial: int = 0
    failed: int = 0


class AdminOverviewData(BaseModel):
    total_achievements: int
    needs_review_count: int
    total_demands: int
    total_matches: int
    intent_status_counts: IntentStatusCounts
    feedback_rating_counts: FeedbackRatingCounts
    pipeline_runs_24h: PipelineStatusCounts


class AdminOverviewResponse(BaseModel):
    code: Literal[0] = 0
    message: str = "success"
    data: AdminOverviewData


# ============================================================
# S-19: Administrator pipeline monitoring models
# ============================================================

AdminPipelineStatus = Literal[
    "running",
    "partial",
    "failed",
]


class AdminPipelineRunItem(BaseModel):
    run_id: str
    stage: str
    status: Literal["running", "success", "partial", "failed"]
    started_at: datetime
    finished_at: datetime | None = None

    object_type: Literal["achievement", "demand"] | None = None
    object_id: str | None = None

    dispatch_status: str | None = None
    attempt_count: int | None = None
    error_summary: str | None = None


class AdminPipelineRunsData(BaseModel):
    items: list[AdminPipelineRunItem]
    pagination: Pagination


class AdminPipelineRunsResponse(BaseModel):
    code: Literal[0] = 0
    message: str = "success"
    data: AdminPipelineRunsData


# ============================================================
# S-19: Safe pipeline error summaries
# ============================================================

def safe_pipeline_error_summary(row: dict) -> str | None:
    """
    Return a safe operational summary.

    Never return raw last_error, traceback, file paths,
    environment variables, or sensitive configuration.
    """
    status = row["status"]
    dispatch_status = row.get("dispatch_status")
    has_dispatch_error = bool(row.get("has_dispatch_error"))

    if has_dispatch_error or dispatch_status == "retryable":
        return "Matching task submission failed"

    if status == "failed":
        return "Pipeline execution failed"

    if status == "partial":
        return "Pipeline completed partially"

    return None


# ============================================================
# S-19 管理员任务重试响应模型
# ============================================================

class AdminPipelineRetryData(BaseModel):
    original_run_id: str
    new_run_id: str
    dispatch_status: Literal["submitted"]


class AdminPipelineRetryResponse(BaseModel):
    code: Literal[0] = 0
    message: str = "success"
    data: AdminPipelineRetryData


# ============================================================
# S-19 Reranker 评测摘要读取
# ============================================================

def _finite_metric(value):
    if type(value) not in (int, float):
        return None
    return float(value) if math.isfinite(value) else None


def _data_dir() -> Path:
    raw = os.getenv("AIM_DATA_DIR", "").strip()
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parents[2] / "data"


def _int_metric(value):
    if type(value) is int:
        return value
    return None


def load_reranker_evaluation() -> dict | None:
    """Read a safe subset of the optional S-16 metrics artifact."""
    metrics_path = _data_dir() / "interim" / "s16_final_metrics.json"

    try:
        with metrics_path.open("r", encoding="utf-8") as file:
            metrics = json.load(file)
    except (OSError, ValueError):
        return None

    if not isinstance(metrics, dict):
        return None

    def metric(section, key):
        obj = metrics.get(section)
        if not isinstance(obj, dict):
            return None
        return _finite_metric(obj.get(key))

    return {
        "pair_auc": metric("pairs", "auc"),
        "b2_pair_auc": metric("b2_pairs", "auc"),
        "query_ndcg_at_10": metric(
            "queries", "mean_ndcg_at_10"
        ),
        "b2_query_ndcg_at_10": metric(
            "b2_queries", "mean_ndcg_at_10"
        ),
        "query_pair_auc": metric("query_pairs", "auc"),
        "b2_query_pair_auc": metric("b2_query_pairs", "auc"),
    }


def load_feedback_retraining() -> dict | None:
    """Read a safe subset of the optional S-22 feedback retraining artifact."""
    metrics_path = _data_dir() / "interim" / "s16_v2_metrics.json"

    try:
        with metrics_path.open("r", encoding="utf-8") as file:
            metrics = json.load(file)
    except (OSError, ValueError):
        return None

    if not isinstance(metrics, dict):
        return None

    audit = metrics.get("audit") if isinstance(metrics.get("audit"), dict) else {}
    v1 = metrics.get("v1") if isinstance(metrics.get("v1"), dict) else {}
    v2 = metrics.get("v2") if isinstance(metrics.get("v2"), dict) else {}
    comp = (
        metrics.get("comparison")
        if isinstance(metrics.get("comparison"), dict)
        else {}
    )

    def nested(obj: dict, section: str, key: str):
        sub = obj.get(section)
        if not isinstance(sub, dict):
            return None
        return _finite_metric(sub.get(key))

    baseline_version = metrics.get("baseline_version")
    candidate_version = metrics.get("candidate_version")

    return {
        "baseline_version": (
            baseline_version if isinstance(baseline_version, str) else None
        ),
        "candidate_version": (
            candidate_version if isinstance(candidate_version, str) else None
        ),
        "base_weak_rows": _int_metric(audit.get("base_weak_rows")),
        "feedback_rows_used": _int_metric(audit.get("feedback_rows_used")),
        # Deduplicated independent positive intent pairs used as implicit positive
        # training samples (excludes intents overlapping explicit feedback or non-positive statuses).
        "intent_rows_used": _int_metric(audit.get("intent_pairs_used")),
        "excluded_eval_overlaps": _int_metric(audit.get("excluded_eval_overlaps")),
        "v1_pair_auc": nested(v1, "pairs", "auc"),
        "v2_pair_auc": nested(v2, "pairs", "auc"),
        "pair_auc_delta": _finite_metric(comp.get("pair_auc_delta")),
        "v1_query_pair_auc": nested(v1, "query_pairs", "auc"),
        "v2_query_pair_auc": nested(v2, "query_pairs", "auc"),
        "query_pair_auc_delta": _finite_metric(comp.get("query_pair_auc_delta")),
        "v1_query_ndcg_at_10": nested(v1, "queries", "mean_ndcg_at_10"),
        "v2_query_ndcg_at_10": nested(v2, "queries", "mean_ndcg_at_10"),
        "query_ndcg_at_10_delta": _finite_metric(
            comp.get("query_ndcg_at_10_delta")
        ),
    }


# ============================================================
# S-19 管理员 Reranker 状态响应模型
# ============================================================

class RerankerEvaluationSummary(BaseModel):
    pair_auc: float | None = None
    b2_pair_auc: float | None = None
    query_ndcg_at_10: float | None = None
    b2_query_ndcg_at_10: float | None = None
    query_pair_auc: float | None = None
    b2_query_pair_auc: float | None = None


class RerankerFeedbackRetrainingSummary(BaseModel):
    baseline_version: str | None = None
    candidate_version: str | None = None
    base_weak_rows: int | None = None
    feedback_rows_used: int | None = None
    intent_rows_used: int | None = None
    excluded_eval_overlaps: int | None = None
    v1_pair_auc: float | None = None
    v2_pair_auc: float | None = None
    pair_auc_delta: float | None = None
    v1_query_pair_auc: float | None = None
    v2_query_pair_auc: float | None = None
    query_pair_auc_delta: float | None = None
    v1_query_ndcg_at_10: float | None = None
    v2_query_ndcg_at_10: float | None = None
    query_ndcg_at_10_delta: float | None = None


class AdminRerankerStatusData(BaseModel):
    enabled: bool
    model: str
    version: str
    supported_dataset_version: str
    model_available: bool
    offline_evaluation: RerankerEvaluationSummary | None = None
    feedback_retraining: RerankerFeedbackRetrainingSummary | None = None


class AdminRerankerStatusResponse(BaseModel):
    code: Literal[0] = 0
    message: str = "success"
    data: AdminRerankerStatusData


# ============================================================
# GET /api/v1/admin/review-queue
# ============================================================

@router.get(
    "/review-queue",
    response_model=ReviewQueueResponse,
    summary="List achievements for administrative review",
)
def list_review_queue(
    review_status: ReviewStatus = Query(
        default="needs_review"
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),  # noqa: B008
):
    """
    List achievements by review status.

    Only administrators may access this endpoint.
    Results are ordered by publication date and achievement ID.
    """
    params = {
        "review_status": review_status,
    }

    # 1. Count achievements matching the review status.
    total = db.execute(
        text("""
            SELECT COUNT(*)
            FROM achievement AS a
            WHERE a.review_status = :review_status
        """),
        params,
    ).scalar_one()

    # 2. Retrieve the requested page.
    rows = db.execute(
        text("""
            SELECT
                a.achievement_id,
                a.title_original,
                a.source,
                a.publication_year,
                a.review_status,
                a.publisher_user_id,
                a.published_at,
                a.reviewed_by,
                a.reviewed_at,
                a.review_note,
                (
                    SELECT t.code
                    FROM achievement_tag AS t
                    WHERE t.achievement_id = a.achievement_id
                      AND t.dimension = 'tech_field'
                      AND t.is_primary = true
                    LIMIT 1
                ) AS primary_tech_field,
                (
                    SELECT e.trl
                    FROM achievement_extraction AS e
                    WHERE e.achievement_id = a.achievement_id
                    LIMIT 1
                ) AS trl
            FROM achievement AS a
            WHERE a.review_status = :review_status
            ORDER BY
                a.published_at DESC NULLS LAST,
                a.achievement_id DESC
            LIMIT :limit
            OFFSET :offset
        """),
        {
            **params,
            "limit": page_size,
            "offset": (page - 1) * page_size,
        },
    ).mappings().all()

    return {
        "code": 0,
        "message": "success",
        "data": {
            "items": [dict(row) for row in rows],
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total": total,
                "total_pages": (
                    total + page_size - 1
                ) // page_size,
            },
        },
    }


# ============================================================
# POST /api/v1/admin/achievements/{achievement_id}/review
# ============================================================

@router.post(
    "/achievements/{achievement_id}/review",
    response_model=AchievementReviewResponse,
    summary="Review and correct an achievement",
)
def review_achievement(
    achievement_id: str,
    request: AchievementReviewRequest,
    db: Session = Depends(get_db),  # noqa: B008
    user: dict = Depends(require_role("admin")),
):
    """
    Approve or reject an achievement and optionally correct its
    primary technology field and TRL.

    Only substantive changes to the primary field or TRL trigger
    match invalidation and asynchronous recalculation.
    """
    # Validate the technical field before starting writes.
    if request.primary_tech_field is not None:
        valid_codes = {
            item["code"]
            for dimension in DIMENSIONS
            if dimension["dimension"] == "tech_field"
            for item in dimension["values"]
        }
        if request.primary_tech_field not in valid_codes:
            raise HTTPException(
                status_code=422,
                detail="Invalid primary technology field",
            )

    run_id = None

    try:
        # Lock the achievement during review.
        record = db.execute(
            text("""
                SELECT
                    achievement_id,
                    publisher_user_id,
                    dataset_version
                FROM achievement
                WHERE achievement_id = :achievement_id
                FOR UPDATE
            """),
            {"achievement_id": achievement_id},
        ).mappings().first()

        if record is None:
            raise HTTPException(
                status_code=404,
                detail="Achievement not found",
            )

        # Read existing primary technical field.
        previous_field = db.execute(
            text("""
                SELECT code
                FROM achievement_tag
                WHERE achievement_id = :achievement_id
                  AND dimension = 'tech_field'
                  AND is_primary = true
            """),
            {"achievement_id": achievement_id},
        ).scalar_one_or_none()

        # Read existing TRL and metrics.
        extraction = db.execute(
            text("""
                SELECT trl, key_metrics
                FROM achievement_extraction
                WHERE achievement_id = :achievement_id
            """),
            {"achievement_id": achievement_id},
        ).mappings().first()

        previous_trl = extraction["trl"] if extraction else None

        field_changed = (
            request.primary_tech_field is not None
            and request.primary_tech_field != previous_field
        )
        trl_changed = (
            request.trl is not None
            and request.trl != previous_trl
        )

        # Update review status and audit fields.
        audit = db.execute(
            text("""
                UPDATE achievement
                SET review_status = :review_status,
                    reviewed_by = :reviewed_by,
                    reviewed_at = now(),
                    review_note = :review_note,
                    updated_at = now()
                WHERE achievement_id = :achievement_id
                RETURNING reviewed_at
            """),
            {
                "achievement_id": achievement_id,
                "review_status": request.review_status,
                "reviewed_by": user["user_id"],
                "review_note": request.review_note,
            },
        ).mappings().one()

        # Correct the primary technology tag only when changed.
        if field_changed:
            db.execute(
                text("""
                    UPDATE achievement_tag
                    SET is_primary = false
                    WHERE achievement_id = :achievement_id
                      AND dimension = 'tech_field'
                      AND is_primary = true
                """),
                {"achievement_id": achievement_id},
            )

            db.execute(
                text("""
                    INSERT INTO achievement_tag (
                        tag_id,
                        achievement_id,
                        dimension,
                        code,
                        is_primary,
                        confidence,
                        method,
                        review_status
                    )
                    VALUES (
                        :tag_id,
                        :achievement_id,
                        'tech_field',
                        :code,
                        true,
                        1.0,
                        'human',
                        'approved'
                    )
                    ON CONFLICT (
                        achievement_id, dimension, code
                    ) DO UPDATE SET
                        is_primary = true,
                        confidence = 1.0,
                        method = 'human',
                        review_status = 'approved'
                """),
                {
                    "tag_id": f"tag_{uuid4().hex[:12]}",
                    "achievement_id": achievement_id,
                    "code": request.primary_tech_field,
                },
            )

        # Correct TRL without discarding existing extraction data.
        if trl_changed:
            if extraction is not None:
                db.execute(
                    text("""
                        UPDATE achievement_extraction
                        SET trl = :trl,
                            review_status = 'approved'
                        WHERE achievement_id = :achievement_id
                    """),
                    {
                        "achievement_id": achievement_id,
                        "trl": request.trl,
                    },
                )
            else:
                _save_achievement_extraction(
                    db=db,
                    achievement_id=achievement_id,
                    record={
                        "dataset_version": record["dataset_version"],
                        "trl": None,
                        "key_metrics": [],
                    },
                    changed={"trl": request.trl},
                    provenance="admin_review",
                )

                db.execute(
                    text("""
                        UPDATE achievement_extraction
                        SET review_status = 'approved'
                        WHERE achievement_id = :achievement_id
                    """),
                    {"achievement_id": achievement_id},
                )

        # Invalidate existing matches only when matching inputs change.
        if field_changed or trl_changed:
            db.execute(
                text("""
                    UPDATE match_score
                    SET is_stale = true
                    WHERE achievement_id = :achievement_id
                """),
                {"achievement_id": achievement_id},
            )

            # Queue recalculation for published achievements.
            if record["publisher_user_id"] is not None:
                run_id = f"run_{uuid4().hex}"

                insert_match_dispatch(
                    db=db,
                    run_id=run_id,
                    object_type="achievement",
                    object_id=achievement_id,
                    user_id=record["publisher_user_id"],
                )

        db.commit()

    except Exception:
        db.rollback()
        raise

    # Dispatch after committing the review and task record.
    if run_id is not None:
        submit_matching_job(db, run_id)

    return {
        "code": 0,
        "message": "success",
        "data": {
            "achievement_id": achievement_id,
            "review_status": request.review_status,
            "reviewed_by": user["user_id"],
            "reviewed_at": audit["reviewed_at"],
            "review_note": request.review_note,
            "primary_tech_field": (
                request.primary_tech_field
                if request.primary_tech_field is not None
                else previous_field
            ),
            "trl": (
                request.trl
                if request.trl is not None
                else previous_trl
            ),
            "run_id": run_id,
        },
    }


# ============================================================
# GET /api/v1/admin/overview
# ============================================================

@router.get(
    "/overview",
    response_model=AdminOverviewResponse,
    summary="Get administrator dashboard statistics",
)
def get_admin_overview(
    db: Session = Depends(get_db),  # noqa: B008
):
    """
    Return global administrator dashboard statistics.

    Counts are calculated directly from database tables.
    Pipeline statistics cover runs started in the past 24 hours.
    """
    row = db.execute(
        text("""
            SELECT
                (SELECT COUNT(*)
                 FROM achievement) AS total_achievements,

                (SELECT COUNT(*)
                 FROM achievement
                 WHERE review_status = 'needs_review')
                    AS needs_review_count,

                (SELECT COUNT(*)
                 FROM demand) AS total_demands,

                (SELECT COUNT(*)
                 FROM match_score) AS total_matches,

                (
                    SELECT jsonb_build_object(
                        'expressed',
                            COUNT(*) FILTER (
                                WHERE status = 'expressed'
                            ),
                        'confirmed',
                            COUNT(*) FILTER (
                                WHERE status = 'confirmed'
                            ),
                        'declined',
                            COUNT(*) FILTER (
                                WHERE status = 'declined'
                            ),
                        'closed',
                            COUNT(*) FILTER (
                                WHERE status = 'closed'
                            )
                    )
                    FROM intent
                ) AS intent_status_counts,

                (
                    SELECT jsonb_build_object(
                        'useful',
                            COUNT(*) FILTER (
                                WHERE rating = 'useful'
                            ),
                        'neutral',
                            COUNT(*) FILTER (
                                WHERE rating = 'neutral'
                            ),
                        'irrelevant',
                            COUNT(*) FILTER (
                                WHERE rating = 'irrelevant'
                            )
                    )
                    FROM match_feedback
                ) AS feedback_rating_counts,

                (
                    SELECT jsonb_build_object(
                        'running',
                            COUNT(*) FILTER (
                                WHERE status = 'running'
                            ),
                        'success',
                            COUNT(*) FILTER (
                                WHERE status = 'success'
                            ),
                        'partial',
                            COUNT(*) FILTER (
                                WHERE status = 'partial'
                            ),
                        'failed',
                            COUNT(*) FILTER (
                                WHERE status = 'failed'
                            )
                    )
                    FROM pipeline_run
                    WHERE started_at >=
                          now() - INTERVAL '24 hours'
                ) AS pipeline_runs_24h
        """)
    ).mappings().one()

    return {
        "code": 0,
        "message": "success",
        "data": dict(row),
    }


# ============================================================
# GET /api/v1/admin/pipeline-runs
# ============================================================

@router.get(
    "/pipeline-runs",
    response_model=AdminPipelineRunsResponse,
    summary="List pipeline runs for administrators",
)
def list_admin_pipeline_runs(
    status: AdminPipelineStatus | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    """
    List global pipeline runs.

    By default, show running, partial, and failed runs.
    Optional status filtering restricts results to one state.
    """
    conditions = [
        "p.status IN ('running', 'partial', 'failed')"
    ]
    params = {}

    # 1. Apply optional status filter.
    if status is not None:
        conditions.append("p.status = :status")
        params["status"] = status

    where_sql = "WHERE " + " AND ".join(conditions)

    # 2. Count matching pipeline runs.
    total = db.execute(
        text(f"""
            SELECT COUNT(*)
            FROM pipeline_run AS p
            {where_sql}
        """),
        params,
    ).scalar_one()

    # 3. Retrieve the requested page with dispatch metadata.
    rows = db.execute(
        text(f"""
            SELECT
                p.run_id,
                p.stage,
                p.status,
                p.started_at,
                p.finished_at,

                d.object_type,
                d.object_id,
                d.dispatch_status,
                d.attempt_count,

                (
                    d.last_error IS NOT NULL
                    AND d.last_error <> ''
                ) AS has_dispatch_error

            FROM pipeline_run AS p

            LEFT JOIN match_dispatch AS d
              ON d.run_id = p.run_id

            {where_sql}

            ORDER BY
                p.started_at DESC,
                p.run_id DESC

            LIMIT :limit
            OFFSET :offset
        """),
        {
            **params,
            "limit": page_size,
            "offset": (page - 1) * page_size,
        },
    ).mappings().all()

    # 4. Convert database rows to safe API objects.
    items = []

    for row in rows:
        item = dict(row)

        item["error_summary"] = safe_pipeline_error_summary(
            item
        )

        # Internal flag is used only to choose a safe summary.
        item.pop("has_dispatch_error", None)

        items.append(item)

    return {
        "code": 0,
        "message": "success",
        "data": {
            "items": items,
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total": total,
                "total_pages": (
                    total + page_size - 1
                ) // page_size,
            },
        },
    }


# ============================================================
# POST /api/v1/admin/pipeline-runs/{run_id}/retry
#
# 功能说明：
# 1. 仅管理员可重试已执行的 failed/partial 任务
# 2. 校验原始任务及匹配投递记录
# 3. 生成新的 run_id，保留原始任务记录
# 4. 复用现有 match_dispatch 持久化投递机制
# 5. 将 retry_of 传给 Worker，保存任务溯源
# 6. 不修改原 pipeline_run，不覆盖历史状态
# ============================================================

@router.post(
    "/pipeline-runs/{run_id}/retry",
    response_model=AdminPipelineRetryResponse,
    status_code=202,
    summary="Retry failed or partial pipeline run",
)
def retry_admin_pipeline_run(
    run_id: str,
    db: Session = Depends(get_db),
):
    try:
        # 1. Check and lock the original run.
        original = db.execute(
            text("""
                SELECT run_id, status
                FROM pipeline_run
                WHERE run_id = :run_id
                FOR UPDATE
            """),
            {"run_id": run_id},
        ).mappings().first()

        if original is None:
            raise HTTPException(
                status_code=404,
                detail="Pipeline run not found",
            )

        # 2. Only failed/partial runs may be retried.
        if original["status"] not in ("failed", "partial"):
            raise HTTPException(
                status_code=409,
                detail="Pipeline run is not retryable",
            )

        # 3. Read existing dispatch information.
        dispatch = db.execute(
            text("""
                SELECT
                    object_type,
                    object_id,
                    publisher_user_id
                FROM match_dispatch
                WHERE run_id = :run_id
            """),
            {"run_id": run_id},
        ).mappings().first()

        if dispatch is None:
            raise HTTPException(
                status_code=409,
                detail="Original matching dispatch not found",
            )

        if dispatch["object_type"] not in (
            "achievement", "demand"
        ):
            raise HTTPException(
                status_code=409,
                detail="Unsupported dispatch object type",
            )

        # 4. Generate a new run ID.
        new_run_id = f"run_{uuid4().hex[:12]}"

        # 5. Insert a new dispatch record.
        db.execute(
            text("""
                INSERT INTO match_dispatch (
                    run_id,
                    object_type,
                    object_id,
                    publisher_user_id,
                    dispatch_status
                )
                VALUES (
                    :new_run_id,
                    :object_type,
                    :object_id,
                    :publisher_user_id,
                    'pending'
                )
            """),
            {
                "new_run_id": new_run_id,
                "object_type": dispatch["object_type"],
                "object_id": dispatch["object_id"],
                "publisher_user_id": dispatch["publisher_user_id"],
            },
        )

        db.commit()

    except Exception:
        db.rollback()
        raise

    # 6. Submit the new task with retry lineage.
    # Requires the signature introduced by PR #58.
    submit_matching_job(
        db,
        new_run_id,
        retry_of=run_id,
    )

    return {
        "code": 0,
        "message": "success",
        "data": {
            "original_run_id": run_id,
            "new_run_id": new_run_id,
            "dispatch_status": "submitted",
        },
    }


# ============================================================
# GET /api/v1/admin/reranker/status
#
# 功能说明：
# 1. 查询 Reranker 配置与模型版本
# 2. 检查本地模型文件是否存在
# 3. 返回 S-16 离线评测摘要
# 4. 为 S-22 反馈重训结果预留字段
# 5. 不泄露内部文件路径、模型内容及敏感配置
# 6. 只允许管理员访问
# ============================================================

@router.get(
    "/reranker/status",
    response_model=AdminRerankerStatusResponse,
    summary="Get reranker operational status",
)
def get_admin_reranker_status():
    info = reranker_info()

    return {
        "code": 0,
        "message": "success",
        "data": {
            "enabled": info["enabled"],
            "model": info["model"],
            "version": info["version"],
            "supported_dataset_version": (
                info["supported_dataset_version"]
            ),
            "model_available": info["model_exists"],
            "offline_evaluation": (
                load_reranker_evaluation()
            ),
            "feedback_retraining": (
                load_feedback_retraining()
            ),
        },
    }
