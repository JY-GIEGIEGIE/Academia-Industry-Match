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
import hashlib
import json
from datetime import date, datetime, timedelta, timezone
import re

from sqlalchemy.exc import IntegrityError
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
from backend.routers.taxonomy import DIMENSIONS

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


def generate_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:12]}"


def content_hash(*values: str | None) -> str:
    normalized = "|".join(
        (value or "").strip()
        for value in values
    )

    return hashlib.sha256(
        normalized.encode("utf-8")
    ).hexdigest()


def insert_match_dispatch(
    db: Session,
    run_id: str,
    object_type: str,
    object_id: str,
    user_id: str,
):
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
                :user_id,
                'pending'
            )
        """),
        {
            "run_id": run_id,
            "object_type": object_type,
            "object_id": object_id,
            "user_id": user_id,
        },
    )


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
        insert_match_dispatch(db, run_id, record_type, record_id, user_id)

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

def generate_content_hash(*values: str | None) -> str:
    normalized = "|".join(
        (value or "").strip() for value in values
    )
    return hashlib.sha256(
        normalized.encode("utf-8")
    ).hexdigest()


def detect_language(title: str, abstract: str) -> str:
    combined = title + " " + abstract

    chinese_count = len(re.findall(r"[\u4e00-\u9fff]", combined))
    english_count = len(re.findall(r"[A-Za-z]", combined))

    if chinese_count and english_count:
        return "mixed"
    if chinese_count:
        return "zh"
    if english_count:
        return "en"
    return "unknown"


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
    db: Session = Depends(get_db),
    user: dict = Depends(require_role("researcher")),
):
    """
    Create a research achievement.
    """

    from backend.routers.taxonomy import DIMENSIONS

    tech_fields = next(
        item["values"]
        for item in DIMENSIONS
        if item["dimension"] == "tech_field"
    )

    valid_codes = {item["code"] for item in tech_fields}

    if request.primary_tech_field not in valid_codes:
        raise HTTPException(
            status_code=422,
            detail="Invalid primary technology field",
        )

    achievement_id = f"ach_user_{uuid4().hex[:12]}"
    run_id = f"run_{uuid4().hex}"

    if request.source_id:
        source_id = request.source_id
    elif request.source == "user_pdf":
        source_id = f"pdf_{uuid4().hex[:12]}"
    else:
        source_id = f"manual_{uuid4().hex[:12]}"

    language = request.language or detect_language(
        request.title_original,
        request.abstract_original,
    )

    publication_year = (
        request.publication_year
        if request.publication_year is not None
        else datetime.now(timezone.utc).year
    )

    achievement_type = request.type or "other"
    source_url = request.source_url or ""
    doi = request.doi or None

    achievement_hash = generate_content_hash(
        request.title_original,
        request.abstract_original,
        doi,
        source_id,
    )

    try:
        # Insert achievement
        db.execute(
            text("""
                INSERT INTO achievement (
                    achievement_id,
                    source,
                    source_id,
                    title_original,
                    abstract_original,
                    doi,
                    source_url,
                    publication_year,
                    type,
                    language,
                    retrieved_at,
                    content_hash,
                    clean_status,
                    review_status,
                    dataset_version,
                    publisher_user_id,
                    published_at
                )
                VALUES (
                    :achievement_id,
                    :source,
                    :source_id,
                    :title_original,
                    :abstract_original,
                    :doi,
                    :source_url,
                    :publication_year,
                    :type,
                    :language,
                    now(),
                    :content_hash,
                    'published',
                    'pending',
                    'v0.1.2',
                    :user_id,
                    now()
                )
            """),
            {
                "achievement_id": achievement_id,
                "source": request.source,
                "source_id": source_id,
                "title_original": request.title_original,
                "abstract_original": request.abstract_original,
                "doi": doi,
                "source_url": source_url,
                "publication_year": publication_year,
                "type": achievement_type,
                "language": language,
                "content_hash": achievement_hash,
                "user_id": user["user_id"],
            },
        )

        # Insert primary technology tag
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
                    'pending'
                )
            """),
            {
                "tag_id": f"tag_{uuid4().hex[:12]}",
                "achievement_id": achievement_id,
                "code": request.primary_tech_field,
            },
        )

        # Insert pending match dispatch
        insert_match_dispatch(
            db=db,
            run_id=run_id,
            object_type="achievement",
            object_id=achievement_id,
            user_id=user["user_id"],
        )

        db.commit()

    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Achievement creation conflict",
        )

    except Exception:
        db.rollback()
        raise

    submit_matching_job(db, run_id)

    return {
        "code": 0,
        "message": "success",
        "data": {
            "achievement_id": achievement_id,
            "run_id": run_id,
        },
    }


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
    db: Session = Depends(get_db),
):
    """Create an enterprise demand and enqueue matching."""

    # Validate primary technology field
    tech_fields = next(
        item["values"]
        for item in DIMENSIONS
        if item["dimension"] == "tech_field"
    )
    valid_codes = {item["code"] for item in tech_fields}

    if request.primary_tech_field not in valid_codes:
        raise HTTPException(
            status_code=422,
            detail="Invalid primary technology field",
        )

    # Prepare required fields
    demand_id = f"dem_user_{uuid4().hex[:12]}"
    tag_id = f"tag_{uuid4().hex[:12]}"
    run_id = f"run_{uuid4().hex}"

    valid_until = (
        request.valid_until
        if request.valid_until is not None
        else date.today() + timedelta(days=90)
    )

    region = request.region or "other"

    normalized_content = "|".join(
        value.strip()
        for value in (
            request.title,
            request.pain_point,
            request.expected_solution,
        )
    )
    demand_hash = hashlib.sha256(
        normalized_content.encode("utf-8")
    ).hexdigest()

    try:
        # Retrieve current user's enterprise association
        account = db.execute(
            text("""
                SELECT enterprise_id, is_demo
                FROM app_user
                WHERE user_id = :user_id
            """),
            {"user_id": user["user_id"]},
        ).mappings().first()

        if account is None:
            raise HTTPException(
                status_code=404,
                detail="User not found",
            )

        enterprise_id = account["enterprise_id"]

        # Legacy demo enterprise account fallback
        if enterprise_id is None and account["is_demo"]:
            enterprise_id = "ent_006"

        if enterprise_id is None:
            raise HTTPException(
                status_code=409,
                detail="Enterprise profile is not linked",
            )

        # Verify the referenced enterprise exists
        enterprise_exists = db.execute(
            text("""
                SELECT 1
                FROM enterprise
                WHERE enterprise_id = :enterprise_id
            """),
            {"enterprise_id": enterprise_id},
        ).first()

        if enterprise_exists is None:
            raise HTTPException(
                status_code=409,
                detail="Enterprise profile does not exist",
            )

        # Insert the new demand
        db.execute(
            text("""
                INSERT INTO demand (
                    demand_id,
                    enterprise_id,
                    title,
                    pain_point,
                    expected_solution,
                    technical_metrics,
                    budget_range,
                    timeline,
                    cooperation_modes,
                    required_trl,
                    tech_fields,
                    application_scenarios,
                    region,
                    status,
                    valid_until,
                    is_simulated,
                    source_note,
                    content_hash,
                    dataset_version,
                    publisher_user_id,
                    published_at
                )
                VALUES (
                    :demand_id,
                    :enterprise_id,
                    :title,
                    :pain_point,
                    :expected_solution,
                    CAST(:technical_metrics AS jsonb),
                    :budget_range,
                    :timeline,
                    CAST(:cooperation_modes AS jsonb),
                    :required_trl,
                    CAST(:tech_fields AS jsonb),
                    CAST(:application_scenarios AS jsonb),
                    :region,
                    'active',
                    :valid_until,
                    false,
                    'user_created',
                    :content_hash,
                    'v0.1.2',
                    :user_id,
                    now()
                )
            """),
            {
                "demand_id": demand_id,
                "enterprise_id": enterprise_id,
                "title": request.title,
                "pain_point": request.pain_point,
                "expected_solution": request.expected_solution,
                "technical_metrics": json.dumps(
                    [
                        item.model_dump()
                        for item in request.technical_metrics
                    ],
                    ensure_ascii=False,
                ),
                "budget_range": request.budget_range,
                "timeline": request.timeline,
                "cooperation_modes": json.dumps(
                    request.cooperation_modes
                ),
                "required_trl": request.required_trl,
                "tech_fields": json.dumps(
                    [request.primary_tech_field]
                ),
                "application_scenarios": json.dumps(
                    request.application_scenarios
                ),
                "region": region,
                "valid_until": valid_until,
                "content_hash": demand_hash,
                "user_id": user["user_id"],
            },
        )

        # Insert human-assigned primary technology tag
        db.execute(
            text("""
                INSERT INTO demand_tag (
                    tag_id,
                    demand_id,
                    dimension,
                    code,
                    is_primary,
                    confidence,
                    method,
                    review_status
                )
                VALUES (
                    :tag_id,
                    :demand_id,
                    'tech_field',
                    :code,
                    true,
                    1.0,
                    'human',
                    'approved'
                )
            """),
            {
                "tag_id": tag_id,
                "demand_id": demand_id,
                "code": request.primary_tech_field,
            },
        )

        # Insert pending matching dispatch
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
                    'demand',
                    :demand_id,
                    :user_id,
                    'pending'
                )
            """),
            {
                "run_id": run_id,
                "demand_id": demand_id,
                "user_id": user["user_id"],
            },
        )

        # Commit all three inserts atomically
        db.commit()

    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Demand creation conflict",
        )

    except Exception:
        db.rollback()
        raise

    # Submit matching job after successful commit
    submit_matching_job(db, run_id)

    # Return response
    return {
        "code": 0,
        "message": "success",
        "data": {
            "demand_id": demand_id,
            "run_id": run_id,
        },
    }
