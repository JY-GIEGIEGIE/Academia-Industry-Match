# ============================================================
# 成果与企业需求匹配结果查询及反馈 API（v0.3.0）
#
# 功能说明：
# 1. 支持从成果或需求双向查询匹配，按分数分页筛选失效状态
# 2. 支持默认 B2/P1 与可选 reranker 分数的排序和展示
# 3. 根据 match_id 返回匹配详情、风险、证据及模型版本
# 4. 聚合成果与需求摘要，保留 B2 回退结果中的空 risk/evidence
# 5. 支持已认证用户提交或幂等更新匹配反馈
# 6. 支持查询当前用户对指定匹配的反馈，未提交时返回 null
# 7. 支持按更新时间倒序分页查询当前用户的历史反馈
# 8. 严格从 JWT 获取用户身份，防止越权读取或提交反馈
# 9. 支持导出匹配评估单 Markdown，包含评分、指标、证据及风险缓释建议
#
# 数据来源：match_score、achievement、demand、enterprise、
#           achievement_tag、achievement_text、achievement_extraction、
#           match_feedback
# 接口：
#   GET  /api/v1/demands/{demand_id}/matches
#   GET  /api/v1/achievements/{achievement_id}/matches
#   GET  /api/v1/matches/{match_id}
#   POST /api/v1/matches/{match_id}/feedback
#   GET  /api/v1/matches/{match_id}/feedback
#   GET  /api/v1/feedback/mine
#   GET  /api/v1/matches/{match_id}/export
# ============================================================

import json
from uuid import uuid4
from datetime import datetime
from typing import Any, Literal
import re

from backend.auth import ErrorResponse, get_current_user
from backend.database import get_db
from backend.routers.achievements import (
    FROM_SQL as ACHIEVEMENT_FROM_SQL,
)
from backend.routers.achievements import (
    SELECT_SQL as ACHIEVEMENT_SELECT_SQL,
)
from backend.routers.achievements import (
    AchievementSummary,
    to_achievement,
)
from backend.routers.demands import (
    FROM_SQL as DEMAND_FROM_SQL,
)
from backend.routers.demands import (
    SELECT_SQL as DEMAND_SELECT_SQL,
)
from backend.routers.demands import (
    DemandSummary,
    to_demand,
)
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

router = APIRouter(
    prefix="/api/v1",
    tags=["Matching Results"],
)


# ---------- Response models ----------

class MatchItem(BaseModel):
    match_id: str
    total_score: float
    tag_score: float
    semantic_score: float
    llm_score: float | None = None
    reranker_score: float | None = None
    ranking_score: float
    ranking: Literal["default", "reranker"] = "default"
    reason: str
    achievement_summary: AchievementSummary
    demand_summary: DemandSummary
    is_stale: bool
    created_at: datetime


class MatchDetail(MatchItem):
    risk: dict[str, Any] | None
    evidence: dict[str, Any] | None
    model: str
    prompt_version: str
    dataset_version: str
    taxonomy_version: str
    embedding_model_version: str
    reranker_model: str | None = None
    reranker_version: str | None = None


class Pagination(BaseModel):
    page: int
    page_size: int
    total: int
    total_pages: int


class MatchListData(BaseModel):
    items: list[MatchItem]
    pagination: Pagination


class MatchListResponse(BaseModel):
    code: Literal[0] = 0
    message: str = "success"
    data: MatchListData


class MatchDetailResponse(BaseModel):
    code: Literal[0] = 0
    message: str = "success"
    data: MatchDetail


class MatchExportData(BaseModel):
    filename: str
    content_type: str = "text/markdown; charset=utf-8"
    markdown: str


class MatchExportResponse(BaseModel):
    code: Literal[0] = 0
    message: str = "success"
    data: MatchExportData



# ---------- S-19: Match evaluation report helpers ----------

EXPORT_MISSING = "待精排/暂缺"


def export_text(value: Any) -> str:
    """Format report values and redact obvious contact information."""
    if value is None or value == "":
        return EXPORT_MISSING

    value = str(value)

    # Prevent obvious email addresses and phone numbers from
    # appearing in report fields or source snippets.
    value = re.sub(
        r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b",
        "[已隐藏邮箱]",
        value,
    )
    # Redact phone-like numbers with grouped digits.
    # Preserve ordinary numeric metrics and unformatted numbers.
    value = re.sub(
        r"(?<![\w+])(?:\+\d{1,3}[\s.-]?)?"
        r"(?:\d{3,4}[\s.-]){2,3}\d{3,4}(?!\w)",
        "[已隐藏电话]",
        value,
    )
    return value.replace("|", r"\|").replace("\n", " ")


def export_score(value: Any) -> str:
    if value is None:
        return EXPORT_MISSING
    return f"{float(value):.2f}"


def render_match_report(
    match: dict,
    ranking: Literal["default", "reranker"],
) -> str:
    """Build a Markdown report from a complete match detail."""
    achievement = match["achievement_summary"]
    demand = match["demand_summary"]
    evidence = match.get("evidence") or {}
    risk = match.get("risk") or {}

    lines = [
        "# 产学研对接匹配评估单",
        "",
        f"- 匹配编号：{export_text(match['match_id'])}",
        f"- 成果：{export_text(achievement.get('title_original'))}",
        f"- 企业需求：{export_text(demand.get('title'))}",
        f"- 排序模式：{ranking}",
        f"- 匹配状态：{'待重算' if match.get('is_stale') else '有效'}",
        "",
        "## 一、匹配评分",
        "",
        "| 评分维度 | 分数 |",
        "| --- | ---: |",
        f"| 综合匹配分数 | {export_score(match.get('total_score'))} |",
        f"| 技术标签分数 | {export_score(match.get('tag_score'))} |",
        f"| 语义匹配分数 | {export_score(match.get('semantic_score'))} |",
        f"| LLM 精排分数 | {export_score(match.get('llm_score'))} |",
        f"| Reranker 分数 | {export_score(match.get('reranker_score'))} |",
        "",
        "## 二、推荐理由",
        "",
        export_text(match.get("reason")),
        "",
        "## 三、量化指标对照",
        "",
        "| 指标 | 成果指标值 | 需求要求 | 单位 | 是否满足 |",
        "| --- | --- | --- | --- | --- |",
    ]

    metrics = evidence.get("metric_matches") or []

    if metrics:
        for metric in metrics:
            matched = metric.get("matched")
            status = (
                EXPORT_MISSING if matched is None
                else "是" if matched else "否"
            )
            lines.append(
                "| "
                + " | ".join([
                    export_text(metric.get("name")),
                    export_text(metric.get("achievement_value")),
                    export_text(metric.get("required_value")),
                    export_text(metric.get("unit")),
                    status,
                ])
                + " |"
            )
    else:
        lines.append(
            f"| {EXPORT_MISSING} | {EXPORT_MISSING} | "
            f"{EXPORT_MISSING} | {EXPORT_MISSING} | {EXPORT_MISSING} |"
        )

    lines.extend([
        "",
        "## 四、可追溯匹配证据",
        "",
    ])

    snippets = evidence.get("snippets") or []

    if snippets:
        for snippet in snippets:
            source = export_text(snippet.get("source_ref"))
            content = export_text(snippet.get("text"))
            lines.extend([
                f"**来源：{source}**",
                "",
                f"> {content}",
                "",
            ])
    else:
        lines.extend([EXPORT_MISSING, ""])

    lines.extend([
        "## 五、四维风险评估",
        "",
        "| 风险维度 | 风险评分（1–5） | 说明 |",
        "| --- | --- | --- |",
    ])

    for key, label in [
        ("technical", "技术风险"),
        ("market", "市场风险"),
        ("ip", "知识产权风险"),
        ("collaboration", "合作风险"),
    ]:
        item = risk.get(key) or {}
        lines.append(
            f"| {label} | {export_text(item.get('score'))} | "
            f"{export_text(item.get('description'))} |"
        )

    overall = risk.get("overall") or {}

    lines.extend([
        "",
        "## 六、综合风险与缓释建议",
        "",
        export_text(overall.get("summary")),
        "",
    ])

    mitigations = overall.get("mitigation") or []

    if mitigations:
        lines.extend(
            f"- {export_text(item)}" for item in mitigations
        )
    else:
        lines.append(f"- {EXPORT_MISSING}")

    return "\n".join(lines) + "\n"


# ---------- S-19: Match feedback schemas ----------

FeedbackRating = Literal[
    "useful",
    "neutral",
    "irrelevant",
]

FeedbackReason = Literal[
    "field_mismatch",
    "trl_gap",
    "metric_shortfall",
    "coop_conflict",
    "evidence_weak",
]


class MatchFeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rating: FeedbackRating
    reason_tags: list[FeedbackReason] = Field(
        default_factory=list
    )
    comment: str | None = Field(
        default=None,
        max_length=300,
    )

    @field_validator("reason_tags")
    @classmethod
    def reject_duplicate_tags(
        cls, value: list[FeedbackReason]
    ) -> list[FeedbackReason]:
        if len(value) != len(set(value)):
            raise ValueError(
                "Duplicate reason tags are not allowed"
            )
        return value



class MatchFeedbackData(BaseModel):
    feedback_id: str
    match_id: str
    user_id: str
    rating: FeedbackRating
    reason_tags: list[FeedbackReason]
    comment: str | None = None
    created_at: datetime
    updated_at: datetime


class MatchFeedbackResponse(BaseModel):
    code: Literal[0] = 0
    message: str = "success"
    data: MatchFeedbackData


class MatchFeedbackOptionalResponse(BaseModel):
    code: Literal[0] = 0
    message: str = "success"
    data: MatchFeedbackData | None = None


class MatchFeedbackListData(BaseModel):
    items: list[MatchFeedbackData]
    pagination: Pagination


class MatchFeedbackListResponse(BaseModel):
    code: Literal[0] = 0
    message: str = "success"
    data: MatchFeedbackListData


# ---------- Matching fields ----------

MATCH_FIELDS = """
    m.match_id,
    m.achievement_id,
    m.demand_id,
    m.total_score,
    m.tag_score,
    m.semantic_score,
    m.llm_score,
    m.reason,
    m.risk,
    m.evidence,
    m.model,
    m.prompt_version,
    m.dataset_version,
    m.taxonomy_version,
    m.embedding_model_version,
    m.is_stale,
    m.created_at,
    m.reranker_score,
    m.reranker_model,
    m.reranker_version
"""


# ---------- Load related summaries in batches ----------

def get_achievement_summaries(db: Session, ids: list[str]):
    if not ids:
        return {}

    query = text(f"""
        {ACHIEVEMENT_SELECT_SQL}
        {ACHIEVEMENT_FROM_SQL}
        WHERE a.achievement_id IN :ids
    """).bindparams(bindparam("ids", expanding=True))

    rows = db.execute(
        query,
        {"ids": list(set(ids))},
    ).mappings().all()

    return {
        row["achievement_id"]: to_achievement(row)
        for row in rows
    }


def get_demand_summaries(db: Session, ids: list[str]):
    if not ids:
        return {}

    query = text(f"""
        {DEMAND_SELECT_SQL}
        {DEMAND_FROM_SQL}
        WHERE d.demand_id IN :ids
    """).bindparams(bindparam("ids", expanding=True))

    rows = db.execute(
        query,
        {"ids": list(set(ids))},
    ).mappings().all()

    return {
        row["demand_id"]: to_demand(row)
        for row in rows
    }


def build_matches(
    db: Session,
    rows,
    detail=False,
    ranking: Literal["default", "reranker"] = "default",
):
    achievements = get_achievement_summaries(
        db,
        [row["achievement_id"] for row in rows],
    )

    demands = get_demand_summaries(
        db,
        [row["demand_id"] for row in rows],
    )

    results = []

    for row in rows:
        item = dict(row)

        achievement_id = item.pop("achievement_id")
        demand_id = item.pop("demand_id")

        if achievement_id not in achievements:
            raise HTTPException(
                status_code=500,
                detail="Matching achievement is missing",
            )

        if demand_id not in demands:
            raise HTTPException(
                status_code=500,
                detail="Matching demand is missing",
            )

        item["achievement_summary"] = achievements[
            achievement_id
        ]
        item["demand_summary"] = demands[demand_id]
        item["reranker_score"] = item.get("reranker_score")
        item["ranking"] = ranking
        item["ranking_score"] = (
            item["reranker_score"]
            if ranking == "reranker"
            else item["total_score"]
        )

        if not detail:
            for key in (
                "risk",
                "evidence",
                "model",
                "prompt_version",
                "dataset_version",
                "taxonomy_version",
                "embedding_model_version",
                "reranker_model",
                "reranker_version",
            ):
                item.pop(key, None)

        results.append(item)

    return results


# ---------- Shared list query ----------

def list_matches(
    db: Session,
    object_type: Literal["achievement", "demand"],
    object_id: str,
    page: int,
    page_size: int,
    min_score: float,
    is_stale: bool,
    ranking: Literal["default", "reranker"] = "default",
):
    # 表名与字段名只能来自内部固定映射。
    definitions = {
        "achievement": ("achievement", "achievement_id"),
        "demand": ("demand", "demand_id"),
    }

    table, id_column = definitions[object_type]

    exists = db.execute(
        text(f"""
            SELECT 1
            FROM {table}
            WHERE {id_column} = :object_id
        """),
        {"object_id": object_id},
    ).first()

    if exists is None:
        raise HTTPException(
            status_code=404,
            detail=f"{object_type.capitalize()} not found",
        )

    score_column = (
        "m.reranker_score" if ranking == "reranker" else "m.total_score"
    )
    reranker_condition = (
        "AND m.reranker_score IS NOT NULL" if ranking == "reranker" else ""
    )
    conditions = f"""
        m.{id_column} = :object_id
        AND {score_column} >= :min_score
        AND m.is_stale = :is_stale
        {reranker_condition}
    """

    params = {
        "object_id": object_id,
        "min_score": min_score,
        "is_stale": is_stale,
    }

    total = db.execute(
        text(f"""
            SELECT COUNT(*)
            FROM match_score AS m
            WHERE {conditions}
        """),
        params,
    ).scalar_one()

    params["limit"] = page_size
    params["offset"] = (page - 1) * page_size

    rows = db.execute(
        text(f"""
            SELECT {MATCH_FIELDS}
            FROM match_score AS m
            WHERE {conditions}
            ORDER BY {score_column} DESC, m.match_id
            LIMIT :limit OFFSET :offset
        """),
        params,
    ).mappings().all()

    return {
        "code": 0,
        "message": "success",
        "data": {
            "items": build_matches(db, rows, ranking=ranking),
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total": total,
                "total_pages": (
                    (total + page_size - 1) // page_size
                ),
            },
        },
    }


# ---------- GET matches by demand ----------

@router.get(
    "/demands/{demand_id}/matches",
    response_model=MatchListResponse,
    summary="Get recommended achievements for a demand",
)
def get_demand_matches(
    demand_id: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    min_score: float = Query(default=0, ge=0, le=100),
    is_stale: bool = False,
    ranking: Literal["default", "reranker"] = Query(default="default"),
    db: Session = Depends(get_db),  # noqa: B008
):
    return list_matches(
        db=db,
        object_type="demand",
        object_id=demand_id,
        page=page,
        page_size=page_size,
        min_score=min_score,
        is_stale=is_stale,
        ranking=ranking,
    )


# ---------- GET matches by achievement ----------

@router.get(
    "/achievements/{achievement_id}/matches",
    response_model=MatchListResponse,
    summary="Get recommended demands for an achievement",
)
def get_achievement_matches(
    achievement_id: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    min_score: float = Query(default=0, ge=0, le=100),
    is_stale: bool = False,
    ranking: Literal["default", "reranker"] = Query(default="default"),
    db: Session = Depends(get_db),  # noqa: B008
):
    return list_matches(
        db=db,
        object_type="achievement",
        object_id=achievement_id,
        page=page,
        page_size=page_size,
        min_score=min_score,
        is_stale=is_stale,
        ranking=ranking,
    )


# ---------- GET one complete match ----------

@router.get(
    "/matches/{match_id}",
    response_model=MatchDetailResponse,
    summary="Get matching result details",
)
def get_match(
    match_id: str,
    ranking: Literal["default", "reranker"] = Query(default="default"),
    db: Session = Depends(get_db),  # noqa: B008
):
    row = db.execute(
        text(f"""
            SELECT {MATCH_FIELDS}
            FROM match_score AS m
            WHERE m.match_id = :match_id
        """),
        {"match_id": match_id},
    ).mappings().first()

    if row is None:
        raise HTTPException(
            status_code=404,
            detail="Match not found",
        )

    if ranking == "reranker" and dict(row).get("reranker_score") is None:
        raise HTTPException(
            status_code=409,
            detail="Reranker score is not available for this match",
        )

    return {
        "code": 0,
        "message": "success",
        "data": build_matches(
            db, [row], detail=True, ranking=ranking
        )[0],
    }


# ---------- S-19: Export match evaluation report ----------

@router.get(
    "/matches/{match_id}/export",
    response_model=MatchExportResponse,
    summary="Export match evaluation report as Markdown",
    responses={
        404: {
            "model": ErrorResponse,
            "description": "Match not found",
        },
        422: {
            "model": ErrorResponse,
            "description": "Unsupported export format",
        },
    },
)
def export_match_report(
    match_id: str,
    export_format: Literal["markdown"] = Query(
        default="markdown",
        alias="format",
    ),
    ranking: Literal["default", "reranker"] = Query(
        default="default"
    ),
    db: Session = Depends(get_db),  # noqa: B008
):
    """
    Export a structured Markdown evaluation report.

    Reuses the existing public match-detail endpoint logic.
    Missing reranker scores and P1 risk/evidence data are
    displayed as placeholders rather than causing an error.
    """
    # Always retrieve the default detail. A missing reranker score
    # must not cause the export to fail with HTTP 409.
    detail = get_match(
        match_id=match_id,
        ranking="default",
        db=db,
    )["data"]

    markdown = render_match_report(
        match=detail,
        ranking=ranking,
    )

    # Restrict the generated filename to safe characters.
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", match_id)

    return {
        "code": 0,
        "message": "success",
        "data": {
            "filename": f"match_report_{safe_id}.md",
            "content_type": "text/markdown; charset=utf-8",
            "markdown": markdown,
        },
    }


# ---------- S-19: Match feedback endpoint ----------

@router.post(
    "/matches/{match_id}/feedback",
    response_model=MatchFeedbackResponse,
    summary="Submit or update match feedback",
    responses={
        401: {"model": ErrorResponse, "description": "Authentication required"},
        404: {"model": ErrorResponse, "description": "Match not found"},
        422: {"model": ErrorResponse, "description": "Invalid feedback data"},
    },
)
def submit_match_feedback(
    match_id: str,
    request: MatchFeedbackRequest,
    user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),  # noqa: B008
):

    """
    Submit or update feedback for an existing matching result.

    All authenticated users may submit feedback. The user ID is
    obtained from JWT authentication, never from the request body.
    PostgreSQL UPSERT preserves feedback_id and created_at when
    updating an existing record.
    """

    user_id = user["user_id"]

    try:
        row = db.execute(
            text("""
                INSERT INTO match_feedback (
                    feedback_id,
                    match_id,
                    user_id,
                    rating,
                    reason_tags,
                    comment
                )
                SELECT
                    :feedback_id,
                    m.match_id,
                    :user_id,
                    :rating,
                    CAST(:reason_tags AS jsonb),
                    :comment
                FROM match_score AS m
                WHERE m.match_id = :match_id

                ON CONFLICT (match_id, user_id)
                DO UPDATE SET
                    rating = EXCLUDED.rating,
                    reason_tags = EXCLUDED.reason_tags,
                    comment = EXCLUDED.comment,
                    updated_at = now()

                RETURNING
                    feedback_id,
                    match_id,
                    user_id,
                    rating,
                    reason_tags,
                    comment,
                    created_at,
                    updated_at
            """),
            {
                "feedback_id": f"fb_{uuid4().hex[:12]}",
                "match_id": match_id,
                "user_id": user_id,
                "rating": request.rating,
                "reason_tags": json.dumps(request.reason_tags),
                "comment": request.comment,
            },
        ).mappings().first()

        if row is None:
            raise HTTPException(
                status_code=404,
                detail="Match not found",
            )

        data = dict(row)

        if isinstance(data.get("reason_tags"), str):
            data["reason_tags"] = json.loads(
                data["reason_tags"]
            )

        db.commit()

    except Exception:
        db.rollback()
        raise

    return {
        "code": 0,
        "message": "success",
        "data": data,
    }


# ---------- S-19: Get current user's match feedback ----------

@router.get(
    "/matches/{match_id}/feedback",
    response_model=MatchFeedbackOptionalResponse,
    summary="Get current user's match feedback",
    responses={
        401: {
            "model": ErrorResponse,
            "description": "Authentication required",
        },
        404: {
            "model": ErrorResponse,
            "description": "Match not found",
        },
    },
)
def get_match_feedback(
    match_id: str,
    user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),  # noqa: B008
):
    """
    Retrieve the authenticated user's feedback for a matching result.

    Return 404 if the match does not exist, or data=null if the
    match exists but the current user has not submitted feedback.
    Feedback belonging to other users is never returned.
    """
    # 1. Check whether the matching result exists.
    exists = db.execute(
        text("""
            SELECT 1
            FROM match_score
            WHERE match_id = :match_id
        """),
        {"match_id": match_id},
    ).first()

    if exists is None:
        raise HTTPException(
            status_code=404,
            detail="Match not found",
        )

    # 2. Retrieve feedback belonging only to the current user.
    row = db.execute(
        text("""
            SELECT
                feedback_id,
                match_id,
                user_id,
                rating,
                reason_tags,
                comment,
                created_at,
                updated_at
            FROM match_feedback
            WHERE match_id = :match_id
              AND user_id = :user_id
        """),
        {
            "match_id": match_id,
            "user_id": user["user_id"],
        },
    ).mappings().first()

    data = dict(row) if row is not None else None

    return {
        "code": 0,
        "message": "success",
        "data": data,
    }


# ---------- S-19: List current user's feedback history ----------

@router.get(
    "/feedback/mine",
    response_model=MatchFeedbackListResponse,
    summary="Get current user's feedback history",
    responses={
        401: {
            "model": ErrorResponse,
            "description": "Authentication required",
        },
        422: {
            "model": ErrorResponse,
            "description": "Invalid pagination parameters",
        },
    },
)
def list_my_feedback(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),  # noqa: B008
):
    """
    Return the authenticated user's paginated feedback history.

    Results are ordered by updated_at descending, with feedback_id
    as a deterministic tie-breaker. Only feedback belonging to the
    current JWT user is returned.
    """
    user_id = user["user_id"]

    # 1. Count the user's feedback records.
    total = db.execute(
        text("""
            SELECT COUNT(*)
            FROM match_feedback
            WHERE user_id = :user_id
        """),
        {"user_id": user_id},
    ).scalar_one()

    # 2. Retrieve the requested page.
    rows = db.execute(
        text("""
            SELECT
                feedback_id,
                match_id,
                user_id,
                rating,
                reason_tags,
                comment,
                created_at,
                updated_at
            FROM match_feedback
            WHERE user_id = :user_id
            ORDER BY updated_at DESC, feedback_id
            LIMIT :limit OFFSET :offset
        """),
        {
            "user_id": user_id,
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
