# ============================================================
# S-19 管理员审核与运维 API（v0.3.0）
#
# 功能说明：
# 1. 为管理员提供科研成果审核队列查询
# 2. 支持审核状态筛选与分页
# 3. 返回成果审核状态、发布信息及审核留痕
# 4. 通过 require_role("admin") 限制访问权限
# 5. 使用统一 API 响应格式
#
# 数据来源：achievement
# 接口：
#   GET /api/v1/admin/review-queue
# ============================================================

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.auth import require_role
from backend.database import get_db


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
                a.review_note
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
