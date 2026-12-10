# ============================================================
# 科研成果与企业需求发布 API
#
# 功能说明：
# 1. 支持发布数据库中已存在的科研成果和企业技术需求
# 2. 通过 JWT 认证和角色权限校验限制发布操作
# 3. 科研人员发布成果，企业用户发布技术需求
# 4. 保存发布者 ID、发布时间及对应业务状态
# 5. 防止重复发布，并区分记录不存在与发布冲突
# 6. 发布成功后通过 Celery 异步触发 S-10 匹配任务
# 7. 返回 run_id，供前端查询匹配任务状态
#
# 数据来源：achievement、demand
# 异步任务：run_match_for_achievement、run_match_for_demand
# 接口：
#   POST /api/v1/achievements
#   POST /api/v1/demands
# ============================================================

from typing import Any, Literal
from uuid import uuid4
from datetime import date

import pymupdf

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    UploadFile,
)
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.auth import ErrorResponse, require_role
from backend.database import get_db
from backend.services.match_dispatch import submit_matching_job

router = APIRouter(prefix="/api/v1", tags=["Publishing"])

CELERY_RETRY_POLICY = {
    "max_retries": 3,
    "interval_start": 0,
    "interval_step": 1,
    "interval_max": 3,
}


def error_responses(role_description: str):
    return {
        401: {
            "model": ErrorResponse,
            "description": "Not authenticated",
        },
        403: {
            "model": ErrorResponse,
            "description": role_description,
        },
        404: {
            "model": ErrorResponse,
            "description": "Record not found",
        },
        409: {
            "model": ErrorResponse,
            "description": "Record already published",
        },
        422: {
            "model": ErrorResponse,
            "description": "Invalid publication request",
        },
        503: {
            "model": ErrorResponse,
            "description": "Matching queue unavailable",
        },
    }


class AchievementPublishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    achievement_id: str = Field(min_length=1)
    updates: dict[str, Any] = Field(default_factory=dict)


class DemandPublishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    demand_id: str = Field(min_length=1)
    updates: dict[str, Any] = Field(default_factory=dict)


class AchievementPublishData(BaseModel):
    achievement_id: str
    run_id: str


class DemandPublishData(BaseModel):
    demand_id: str
    run_id: str


class AchievementPublishResponse(BaseModel):
    code: int = 0
    message: str = "success"
    data: AchievementPublishData


class DemandPublishResponse(BaseModel):
    code: int = 0
    message: str = "success"
    data: DemandPublishData


# ---------- S-19: DOI import schemas ----------

class DOIImportRequest(BaseModel):
    doi: str = Field(min_length=1)


class DOIImportData(BaseModel):
    source: Literal["openalex"] = "openalex"
    source_id: str
    doi: str
    source_url: str
    title_original: str
    abstract_original: str
    publication_year: int | None = None
    type: str = "article"
    language: str = "en"


class DOIImportResponse(BaseModel):
    code: int = 0
    message: str = "success"
    data: DOIImportData


# ---------- S-19: PDF import schemas ----------

class PDFImportData(BaseModel):
    source: Literal["user_pdf"] = "user_pdf"
    type: Literal["article"] = "article"
    title_original: str
    abstract_original: str
    suggested_tech_field: str | None = None
    suggested_trl: int | None = Field(
        default=None,
        ge=1,
        le=9,
    )
    suggested_metrics: list[dict[str, Any]] = Field(
        default_factory=list,
    )
    raw_excerpt: str


class PDFImportResponse(BaseModel):
    code: int = 0
    message: str = "success"
    data: PDFImportData


# ---------- S-19: Achievement creation schemas ----------

class AchievementCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title_original: str = Field(min_length=1)
    abstract_original: str = Field(min_length=30)
    primary_tech_field: str = Field(min_length=1)

    source: Literal[
        "user_manual", "openalex", "user_pdf"
    ] = "user_manual"

    source_id: str | None = None
    doi: str | None = None
    source_url: str | None = None
    publication_year: int | None = Field(
        default=None,
        ge=1900,
        le=2100,
    )
    type: Literal[
              "article",
              "review",
              "preprint",
              "patent",
              "other",
          ] | None = None
    language: Literal["en", "zh", "mixed", "unknown"] | None = None
    trl: int | None = Field(default=None, ge=1, le=9)
    application_scenarios: list[str] = Field(
        default_factory=list
    )
    cooperation_modes: list[str] = Field(
        default_factory=list
    )
    key_metrics: list[dict[str, Any]] = Field(
        default_factory=list
    )


class AchievementCreateData(BaseModel):
    achievement_id: str
    run_id: str


class AchievementCreateResponse(BaseModel):
    code: Literal[0] = 0
    message: str = "success"
    data: AchievementCreateData


# ---------- S-19: Demand creation schemas ----------

class TechnicalMetric(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    operator: str = Field(min_length=1)
    value: str | float | int
    unit: str = ""


class DemandCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1)
    pain_point: str = Field(min_length=1)
    expected_solution: str = Field(min_length=1)
    required_trl: int = Field(ge=1, le=9)
    primary_tech_field: str = Field(min_length=1)

    technical_metrics: list[TechnicalMetric] = Field(
        default_factory=list
    )
    budget_range: str | None = None
    timeline: str | None = None
    cooperation_modes: list[str] = Field(
        default_factory=list
    )
    application_scenarios: list[str] = Field(
        default_factory=list
    )
    region: Literal[
                "yangtze_delta",
                "pearl_river_delta",
                "beijing_tianjin_hebei",
                "chengdu_chongqing",
                "other",
                "any",
            ] | None = None
    valid_until: date | None = None


class DemandCreateData(BaseModel):
    demand_id: str
    run_id: str


class DemandCreateResponse(BaseModel):
    code: Literal[0] = 0
    message: str = "success"
    data: DemandCreateData


def publish_record(
    db: Session,
    record_type: str,
    record_id: str,
    user_id: str,
    updates: dict,
):
    # MVP: only existing records, with no text edits.
    if updates:
        raise HTTPException(
            status_code=422,
            detail="updates must be empty for MVP",
        )

    run_id = f"run_{uuid4().hex}"

    if record_type == "achievement":
        query = text("""
                        UPDATE achievement
                        SET publisher_user_id = :user_id,
                            published_at = now(),
                            clean_status = 'published'
                        WHERE achievement_id = :record_id
                          AND publisher_user_id IS NULL
                        RETURNING achievement_id
                    """)
    elif record_type == "demand":
        query = text("""
                        UPDATE demand
                        SET publisher_user_id = :user_id,
                            published_at = now(),
                            status = 'active'
                        WHERE demand_id = :record_id
                          AND publisher_user_id IS NULL
                        RETURNING demand_id
                    """)
    else:
        raise ValueError("Unsupported record type")

    try:
        result = db.execute(
            query,
            {
                "user_id": user_id,
                "record_id": record_id,
            },
        ).scalar_one_or_none()

        if result is None:
            table = (
                "achievement"
                if record_type == "achievement"
                else "demand"
            )
            id_column = (
                "achievement_id"
                if record_type == "achievement"
                else "demand_id"
            )

            exists = db.execute(
                text(
                    f"SELECT 1 FROM {table} "
                    f"WHERE {id_column} = :record_id"
                ),
                {"record_id": record_id},
            ).first()

            db.rollback()

            if exists is None:
                raise HTTPException(
                    status_code=404,
                    detail="Record not found",
                )

            raise HTTPException(
                status_code=409,
                detail="Record already published",
            )

        # 同一数据库事务内保存发布状态和待投递任务。
        # 确保发布成功时始终有可恢复的匹配任务记录。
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
                                :run_id,
                                :object_type,
                                :object_id,
                                :publisher_user_id,
                                'pending'
                            )
                        """),
            {
                "run_id": run_id,
                "object_type": record_type,
                "object_id": record_id,
                "publisher_user_id": user_id,
            },
        )

        db.commit()

    except Exception:
        db.rollback()
        raise

    return run_id


@router.post(
    "/achievements",
    response_model=AchievementPublishResponse,
    responses=error_responses("Researcher role required"),
)
def publish_achievement(
    request: AchievementPublishRequest,
    db: Session = Depends(get_db),
    user: dict = Depends(require_role("researcher")),
):
    run_id = publish_record(
        db=db,
        record_type="achievement",
        record_id=request.achievement_id,
        user_id=user["user_id"],
        updates=request.updates,
    )

    submit_matching_job(db, run_id)

    return {
        "code": 0,
        "message": "success",
        "data": {
            "achievement_id": request.achievement_id,
            "run_id": run_id,
        },
    }


@router.post(
    "/demands",
    response_model=DemandPublishResponse,
    responses=error_responses("Enterprise role required"),
)
def publish_demand(
    request: DemandPublishRequest,
    db: Session = Depends(get_db),
    user: dict = Depends(require_role("enterprise")),
):
    run_id = publish_record(
        db=db,
        record_type="demand",
        record_id=request.demand_id,
        user_id=user["user_id"],
        updates=request.updates,
    )

    submit_matching_job(db, run_id)

    return {
        "code": 0,
        "message": "success",
        "data": {
            "demand_id": request.demand_id,
            "run_id": run_id,
        },
    }


# ---------- S-19: DOI import endpoint ----------

@router.post(
    "/achievements/import/doi",
    response_model=DOIImportResponse,
    summary="Import achievement metadata from DOI",
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        502: {"model": ErrorResponse},
        503: {"model": ErrorResponse},
    },
)
def import_achievement_doi(
    request: DOIImportRequest,
    user: dict = Depends(require_role("researcher")),
):
    """
    Retrieve achievement metadata from OpenAlex using a DOI.

    S-19 API skeleton: OpenAlex integration is pending.
    This endpoint does not persist data.
    """
    raise HTTPException(
        status_code=503,
        detail="DOI import not yet available",
    )


# ---------- S-19: PDF import endpoint ----------

MAX_PDF_SIZE = 10 * 1024 * 1024


@router.post(
    "/achievements/import/pdf",
    response_model=PDFImportResponse,
    summary="Import achievement metadata from PDF",
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        413: {"model": ErrorResponse},
        415: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        502: {"model": ErrorResponse},
        503: {"model": ErrorResponse},
    },
)
async def import_achievement_pdf(
    file: UploadFile = File(...),
    user: dict = Depends(require_role("researcher")),
):
    """
    Extract achievement metadata from a PDF.

    S-19 API skeleton: PDF extraction and LLM integration
    are not yet implemented.
    """
    if (
        file.content_type != "application/pdf"
        or not (file.filename or "").lower().endswith(".pdf")
    ):
        raise HTTPException(
            status_code=415,
            detail="Only PDF files are supported",
        )

    content = await file.read(MAX_PDF_SIZE + 1)

    if len(content) > MAX_PDF_SIZE:
        raise HTTPException(
            status_code=413,
            detail="PDF exceeds 10 MB limit",
        )

    if not content:
        raise HTTPException(
            status_code=422,
            detail="PDF file is empty",
        )

    if not content.startswith(b"%PDF-"):
        raise HTTPException(
            status_code=422,
            detail="Invalid PDF content; try DOI import or manual entry",
        )

    try:
        with pymupdf.open(stream=content, filetype="pdf") as document:
            if document.needs_pass:
                raise HTTPException(
                    status_code=422,
                    detail="Encrypted PDF; try DOI import or manual entry",
                )

            if document.page_count == 0:
                raise HTTPException(
                    status_code=422,
                    detail="PDF contains no pages; try DOI import or manual entry",
                )

            # Only inspect the first three pages, as required by v0.3.0.
            extracted_text = "\n".join(
                document.load_page(index).get_text("text")
                for index in range(min(3, document.page_count))
            )
    except (pymupdf.FileDataError, pymupdf.EmptyFileError, RuntimeError, ValueError):
        raise HTTPException(
            status_code=422,
            detail="Unreadable or corrupt PDF; try DOI import or manual entry",
        ) from None

    valid_characters = sum(
        char.isprintable() and not char.isspace()
        for char in extracted_text
    )
    if valid_characters < 100:
        raise HTTPException(
            status_code=422,
            detail=(
                "PDF has insufficient extractable text (possibly scanned); "
                "try DOI import or manual entry"
            ),
        )

    raise HTTPException(
        status_code=503,
        detail="PDF extraction not yet available",
    )


# ---------- S-19: Achievement creation endpoint ----------

@router.post(
    "/achievements/create",
    response_model=AchievementCreateResponse,
    summary="Create a new research achievement",
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        503: {"model": ErrorResponse},
    },
)
def create_achievement(
    request: AchievementCreateRequest,
    user: dict = Depends(require_role("researcher")),
):
    """
    Create a research achievement.

    S-19 initial API skeleton.
    Database persistence and matching pipeline integration
    are not implemented yet.
    """
    raise HTTPException(
        status_code=503,
        detail="Achievement creation not yet available",
    )


# ---------- S-19: Demand creation endpoint ----------

@router.post(
    "/demands/create",
    response_model=DemandCreateResponse,
    summary="Create a new enterprise technology demand",
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        503: {"model": ErrorResponse},
    },
)
def create_demand(
    request: DemandCreateRequest,
    user: dict = Depends(require_role("enterprise")),
):
    """
    Create a new enterprise technology demand.

    S-19 initial API skeleton.
    Database persistence and matching pipeline integration
    are not implemented yet.
    """
    raise HTTPException(
        status_code=503,
        detail="Demand creation not yet available",
    )
