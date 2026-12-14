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
import asyncio
import logging
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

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

from scripts.common.llm_client import DashScopeClient, LlmClientError

router = APIRouter(prefix="/api/v1", tags=["Publishing"])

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
    dispatch_status: Literal["submitted", "retryable"] = "submitted"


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
    dispatch_status: Literal["submitted", "retryable"] = "submitted"


class DemandCreateResponse(BaseModel):
    code: Literal[0] = 0
    message: str = "success"
    data: DemandCreateData


# ---------- S-19: Explicit PUT response schemas ----------

class AchievementUpdateData(BaseModel):
    achievement_id: str
    run_id: str | None = None


class AchievementUpdateResponse(BaseModel):
    code: Literal[0] = 0
    message: str = "success"
    data: AchievementUpdateData


class DemandUpdateData(BaseModel):
    demand_id: str
    run_id: str | None = None


class DemandUpdateResponse(BaseModel):
    code: Literal[0] = 0
    message: str = "success"
    data: DemandUpdateData


class AchievementUpdateRequest(BaseModel):
    """Editable achievement fields aligned with the create request."""
    model_config = ConfigDict(extra="forbid")

    title_original: str | None = Field(default=None, min_length=1)
    abstract_original: str | None = Field(default=None, min_length=30)
    primary_tech_field: str | None = Field(default=None, min_length=1)
    source: Literal["user_manual", "openalex", "user_pdf"] | None = None
    source_id: str | None = Field(default=None, min_length=1)
    doi: str | None = None
    source_url: str | None = None
    publication_year: int | None = Field(default=None, ge=1900, le=2100)
    type: Literal["article", "review", "preprint", "patent", "other"] | None = None
    language: Literal["en", "zh", "mixed", "unknown"] | None = None
    trl: int | None = Field(default=None, ge=1, le=9)
    application_scenarios: list[str] | None = None
    cooperation_modes: list[str] | None = None
    key_metrics: list[dict[str, Any]] | None = None


class DemandUpdateRequest(BaseModel):
    """Editable demand fields aligned with the create request."""
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1)
    pain_point: str | None = Field(default=None, min_length=1)
    expected_solution: str | None = Field(default=None, min_length=1)
    required_trl: int | None = Field(default=None, ge=1, le=9)
    primary_tech_field: str | None = Field(default=None, min_length=1)
    technical_metrics: list[TechnicalMetric] | None = None
    budget_range: str | None = None
    timeline: str | None = None
    cooperation_modes: list[str] | None = None
    application_scenarios: list[str] | None = None
    region: Literal[
        "yangtze_delta", "pearl_river_delta", "beijing_tianjin_hebei",
        "chengdu_chongqing", "other", "any",
    ] | None = None
    valid_until: date | None = None


# Classification follows the matching input: substantive descriptions,
# technical conditions and applications affect recommendations.
# Contract §3.2.5 lists cooperation_modes as a core matching field for both
# objects: the demand side feeds P1's _demand_context, and both sides feed
# the worker-facing tags, so editing it must invalidate old matches.
ACHIEVEMENT_CORE_FIELDS = {
    "title_original", "abstract_original", "primary_tech_field", "trl",
    "application_scenarios", "cooperation_modes", "key_metrics",
}
DEMAND_CORE_FIELDS = {
    "title", "pain_point", "expected_solution", "required_trl",
    "primary_tech_field", "technical_metrics", "application_scenarios",
    "cooperation_modes",
}

ACHIEVEMENT_METADATA_FIELDS = {
    "source", "source_id", "doi", "source_url", "publication_year",
    "type", "language",
}
DEMAND_JSON_FIELDS = {
    "technical_metrics", "cooperation_modes", "application_scenarios",
}
DEMAND_NON_CORE_FIELDS = {"budget_range", "timeline", "region", "valid_until"}


def _json_value(value):
    """Normalize JSONB values from PostgreSQL or TestClient fixtures."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return value
    return value


def _validate_enum_list(dimension_name: str, values: list[str]) -> None:
    dimension = next(
        item for item in DIMENSIONS if item["dimension"] == dimension_name
    )
    allowed = {item["code"] for item in dimension["values"]}
    if len(set(values)) != len(values) or any(v not in allowed for v in values):
        raise HTTPException(status_code=422, detail=f"Invalid {dimension_name} codes")


def _load_edit_related_values(db: Session, kind: str, object_id: str, changes: dict) -> dict:
    """Read mutable fields stored outside the parent row under the edit lock."""
    related = {}
    if "primary_tech_field" in changes:
        table, col = (("achievement_tag", "achievement_id") if kind == "achievement"
                      else ("demand_tag", "demand_id"))
        related["primary_tech_field"] = db.execute(text(f"""
            SELECT code FROM {table}
            WHERE {col} = :object_id AND dimension = 'tech_field'
              AND is_primary = true
        """), {"object_id": object_id}).scalar_one_or_none()
    if kind == "achievement":
        if "trl" in changes or "key_metrics" in changes:
            row = db.execute(text("""
                SELECT trl, key_metrics FROM achievement_extraction
                WHERE achievement_id = :object_id
            """), {"object_id": object_id}).mappings().first()
            related["trl"] = row["trl"] if row else None
            related["key_metrics"] = _json_value(row["key_metrics"]) if row else []
        for field, dimension in (("application_scenarios", "application_scenario"),
                                 ("cooperation_modes", "cooperation_mode")):
            if field in changes:
                rows = db.execute(text("""
                    SELECT code FROM achievement_tag
                    WHERE achievement_id = :object_id AND dimension = :dimension
                """), {"object_id": object_id, "dimension": dimension}).scalars().all()
                related[field] = sorted(rows)
    return related


def changed_edit_fields(db: Session, kind: str, object_id: str,
                        record: dict, changes: dict) -> dict:
    """Compare supplied values to DB values, including tags and extraction."""
    related = _load_edit_related_values(db, kind, object_id, changes)
    changed = {}
    for key, value in changes.items():
        previous = related[key] if key in related else record.get(key)
        previous = _json_value(previous)
        value = _json_value(value)
        if key in {"application_scenarios", "cooperation_modes"}:
            if sorted(previous or []) != sorted(value):
                changed[key] = value
        elif previous != value:
            changed[key] = value
    return changed


def _replace_achievement_dimension(db: Session, achievement_id: str,
                                   dimension: str, codes: list[str]):
    """Replace explicit multi-valued user tags within the edit transaction."""
    db.execute(text("""
        DELETE FROM achievement_tag
        WHERE achievement_id = :object_id AND dimension = :dimension
    """), {"object_id": achievement_id, "dimension": dimension})
    for code in codes:
        db.execute(text("""
            INSERT INTO achievement_tag (
                tag_id, achievement_id, dimension, code, is_primary,
                confidence, method, review_status
            ) VALUES (
                :tag_id, :object_id, :dimension, :code, false,
                1.0, 'human', 'pending'
            )
        """), {"tag_id": f"tag_{uuid4().hex[:12]}", "object_id": achievement_id,
               "dimension": dimension, "code": code})


def _save_achievement_extraction(db: Session, achievement_id: str,
                                 record: dict, changed: dict,
                                 *, provenance: str = "manual_edit"):
    """Persist TRL/metrics with a provenance pipeline_run for the FK."""
    if not {"trl", "key_metrics"}.intersection(changed):
        return
    extraction_run_id = f"run_{uuid4().hex}"
    db.execute(text("""
        INSERT INTO pipeline_run (
            run_id, stage, started_at, finished_at, status,
            input_count, output_count, config, dataset_version
        ) VALUES (
            :run_id, 'extract', now(), now(), 'success',
            1, 1, CAST(:config AS jsonb), :dataset_version
        )
    """), {"run_id": extraction_run_id,
           "config": json.dumps({"source": provenance, "object_id": achievement_id}),
           "dataset_version": record.get("dataset_version") or "v0.1.2"})
    db.execute(text("""
        INSERT INTO achievement_extraction (
            extraction_id, achievement_id, trl, key_metrics, ip_status,
            extraction_run_id, model, prompt_version, review_status
        ) VALUES (
            :extraction_id, :object_id, :trl, CAST(:key_metrics AS jsonb),
            'unknown', :run_id, 'human', 'manual-edit-v1', 'pending'
        )
        ON CONFLICT (achievement_id) DO UPDATE SET
            trl = EXCLUDED.trl,
            key_metrics = EXCLUDED.key_metrics,
            extraction_run_id = EXCLUDED.extraction_run_id,
            model = 'human',
            prompt_version = 'manual-edit-v1',
            review_status = 'pending'
    """), {"extraction_id": f"ext_{uuid4().hex[:12]}",
           "object_id": achievement_id,
           "trl": changed.get("trl", record.get("trl")),
           "key_metrics": json.dumps(changed.get("key_metrics", record.get("key_metrics") or []), ensure_ascii=False),
           "run_id": extraction_run_id})



def validate_tech_field(code: str) -> None:
    valid_codes = {
        item["code"]
        for dimension in DIMENSIONS
        if dimension["dimension"] == "tech_field"
        for item in dimension["values"]
    }
    if code not in valid_codes:
        raise HTTPException(
            status_code=422,
            detail="Invalid primary technology field",
        )


def update_primary_tag(
    db: Session,
    table: str,
    id_column: str,
    object_id: str,
    code: str,
) -> None:
    """Demote the previous primary tag, then promote or insert the new one.

    Keep old technology tags as secondary records so their review status,
    evidence and model provenance are not lost. The old primary is demoted
    before promotion to satisfy the achievement partial unique index.
    """

    # SQL identifiers are selected exclusively from this fixed allowlist.
    if (table, id_column) not in {
        ("achievement_tag", "achievement_id"),
        ("demand_tag", "demand_id"),
    }:
        raise ValueError("Unsupported tag table")

    # A publisher must not approve an achievement tag by editing it.
    review_status = "pending" if table == "achievement_tag" else "approved"

    # Preserve the old row (including method/model/evidence), only clear the
    # primary flag. No DELETE is used, even when promoting an existing tag.
    db.execute(
        text(f"""
            UPDATE {table}
            SET is_primary = false
            WHERE {id_column} = :object_id
              AND dimension = 'tech_field'
              AND is_primary = true
        """),
        {"object_id": object_id},
    )

    # The target code might already exist as a secondary tag. The natural
    # unique key allows promotion without deleting/recreating that row.
    db.execute(
        text(f"""
            INSERT INTO {table} (
                tag_id, {id_column}, dimension, code,
                is_primary, confidence, method, review_status
            )
            VALUES (
                :tag_id, :object_id, 'tech_field', :code,
                true, 1.0, 'human', :review_status
            )
            ON CONFLICT ({id_column}, dimension, code) DO UPDATE
            SET is_primary = true,
                confidence = 1.0,
                method = 'human',
                review_status = EXCLUDED.review_status
        """),
        {
            "tag_id": f"tag_{uuid4().hex[:12]}",
            "object_id": object_id,
            "code": code,
            "review_status": review_status,
        },
    )


def invalidate_and_enqueue(
    db: Session,
    object_type: str,
    object_id: str,
    user_id: str,
) -> str:
    """Mark old matches stale and register a new matching job."""

    if object_type == "achievement":
        query = """
            UPDATE match_score
            SET is_stale = true
            WHERE achievement_id = :object_id
        """
    elif object_type == "demand":
        query = """
            UPDATE match_score
            SET is_stale = true
            WHERE demand_id = :object_id
        """
    else:
        raise ValueError("Unsupported object type")

    db.execute(text(query), {"object_id": object_id})

    run_id = f"run_{uuid4().hex}"

    insert_match_dispatch(db, run_id, object_type, object_id, user_id)

    return run_id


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


OPENALEX_URL = "https://api.openalex.org/works/"
OPENALEX_TIMEOUT = 12
OPENALEX_MAX_ATTEMPTS = 3
OPENALEX_RETRY_STATUSES = {429, 503}
OPENALEX_RETRY_DELAY = 0.25


def normalize_doi(value: str) -> str:
    doi = value.strip()
    doi = re.sub(
        r"^(https?://(dx\.)?doi\.org/|doi:\s*)",
        "",
        doi,
        flags=re.IGNORECASE,
    )
    doi = urllib.parse.unquote(doi)

    if not re.fullmatch(r"10\.\d{4,9}/\S+", doi):
        raise HTTPException(
            status_code=422,
            detail="Invalid DOI format",
        )
    return doi


def reconstruct_abstract(index: dict | None) -> str:
    if not index:
        return ""

    positions = {}
    for word, offsets in index.items():
        for position in offsets:
            positions[position] = word

    return " ".join(
        word for _, word in sorted(positions.items())
    )


def fetch_openalex_work(doi: str) -> dict:
    """Fetch OpenAlex metadata with bounded retries for transient errors."""
    # Validate before making any upstream request.
    doi = normalize_doi(doi)
    url = OPENALEX_URL + urllib.parse.quote(
        f"https://doi.org/{doi}",
        safe="",
    )

    mailto = os.getenv("OPENALEX_MAILTO", "").strip()
    if mailto:
        url += "?" + urllib.parse.urlencode({"mailto": mailto})

    headers = {
        "Accept": "application/json",
        "User-Agent": "AcademiaIndustryMatch/0.3",
    }
    if mailto:
        headers["User-Agent"] += f" (mailto:{mailto})"
    request = urllib.request.Request(url, headers=headers)

    for attempt in range(OPENALEX_MAX_ATTEMPTS):
        try:
            with urllib.request.urlopen(request, timeout=OPENALEX_TIMEOUT) as response:
                return json.load(response)

        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise HTTPException(
                    status_code=404,
                    detail="DOI not found in OpenAlex",
                ) from exc
            if (
                exc.code in OPENALEX_RETRY_STATUSES
                and attempt < OPENALEX_MAX_ATTEMPTS - 1
            ):
                time.sleep(OPENALEX_RETRY_DELAY * (2 ** attempt))
                continue
            raise HTTPException(
                status_code=502,
                detail="OpenAlex request failed",
            ) from exc

        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = (
                exc.reason if isinstance(exc, urllib.error.URLError) else exc
            )
            retryable = isinstance(
                reason, (TimeoutError, ConnectionError, socket.timeout)
            )
            if retryable and attempt < OPENALEX_MAX_ATTEMPTS - 1:
                time.sleep(OPENALEX_RETRY_DELAY * (2 ** attempt))
                continue
            raise HTTPException(
                status_code=502,
                detail="OpenAlex is unavailable or returned invalid data",
            ) from exc

        except (ValueError, UnicodeError) as exc:
            # A malformed response is not a transient connection failure.
            raise HTTPException(
                status_code=502,
                detail="OpenAlex is unavailable or returned invalid data",
            ) from exc

    raise HTTPException(status_code=502, detail="OpenAlex request failed")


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
    """
    doi = normalize_doi(request.doi)
    work = fetch_openalex_work(doi)

    source_id = str(work.get("id") or "").rsplit("/", 1)[-1]
    title = (work.get("title") or "").strip()
    abstract = reconstruct_abstract(
        work.get("abstract_inverted_index")
    )

    if not source_id or not title:
        raise HTTPException(
            status_code=502,
            detail="OpenAlex returned incomplete metadata",
        )

    # A valid OpenAlex record can lack an indexed abstract. Return an editable
    # draft; /achievements/create still validates the manually completed text.

    work_type = work.get("type") or "article"
    allowed_types = {
        "article", "review", "preprint", "patent", "other"
    }
    if work_type not in allowed_types:
        work_type = "other"

    return {
        "code": 0,
        "message": "success",
        "data": {
            "source": "openalex",
            "source_id": source_id,
            "doi": doi,
            "source_url": (
                work.get("primary_location", {})
                .get("landing_page_url")
                if isinstance(work.get("primary_location"), dict)
                else None
            ) or f"https://doi.org/{doi}",
            "title_original": title,
            "abstract_original": abstract,
            "publication_year": work.get("publication_year"),
            "type": work_type,
            "language": (
                work.get("language")
                if work.get("language") in {"en", "zh", "mixed", "unknown"}
                else "unknown"
            ),
        },
    }


# ---------- S-19: PDF import endpoint ----------

MAX_PDF_SIZE = 10 * 1024 * 1024


def extract_pdf_metadata(text: str) -> dict:
    """Extract research metadata using the shared DashScope client."""

    allowed_fields = {
        item["code"]
        for dimension in DIMENSIONS
        if dimension["dimension"] == "tech_field"
        for item in dimension["values"]
    }

    prompt = f"""
Extract structured metadata from this research paper.

Return ONLY a JSON object with these fields:
- title_original: string
- abstract_original: string
- suggested_tech_field: one of {sorted(allowed_fields)}, or null
- suggested_trl: integer 1-9, or null
- suggested_metrics: array of objects with metric information

Rules:
1. Do not invent information.
2. Preserve the paper's original language.
3. If a field cannot be determined, use null or [].
4. Only use information explicitly supported by the PDF.

PDF text:
{text[:15000]}
"""

    client = DashScopeClient(
        timeout=30,
        max_retries=1,
    )

    result = client.chat_json(
        [
            {
                "role": "system",
                "content": "You extract scientific metadata into JSON.",
            },
            {
                "role": "user",
                "content": prompt,
            },
        ],
        max_tokens=1200,
    )

    if not isinstance(result, dict):
        raise ValueError("LLM returned an invalid object")

    return result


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

    # Extract metadata using the shared LLM client.
    try:
        metadata = await asyncio.to_thread(
            extract_pdf_metadata,
            extracted_text,
        )

    except (LlmClientError, ValueError, TimeoutError) as exc:
        logging.getLogger(__name__).exception(
            "PDF metadata extraction failed"
        )
        raise HTTPException(
            status_code=502,
            detail="PDF metadata extraction failed",
        ) from exc

    title = metadata.get("title_original")
    abstract = metadata.get("abstract_original")

    if not isinstance(title, str) or not title.strip():
        raise HTTPException(
            status_code=502,
            detail="LLM did not return a valid title",
        )

    if not isinstance(abstract, str) or not abstract.strip():
        raise HTTPException(
            status_code=502,
            detail="LLM did not return a valid abstract",
        )

    tech_field = metadata.get("suggested_tech_field")
    valid_codes = {
        item["code"]
        for dimension in DIMENSIONS
        if dimension["dimension"] == "tech_field"
        for item in dimension["values"]
    }

    if tech_field not in valid_codes:
        tech_field = None

    trl = metadata.get("suggested_trl")
    if type(trl) is not int or not 1 <= trl <= 9:
        trl = None

    metrics = metadata.get("suggested_metrics")
    if not isinstance(metrics, list):
        metrics = []
    metrics = [
        metric for metric in metrics
        if isinstance(metric, dict)
    ]

    return {
        "code": 0,
        "message": "success",
        "data": {
            "source": "user_pdf",
            "type": "article",
            "title_original": title.strip(),
            "abstract_original": abstract.strip(),
            "suggested_tech_field": tech_field,
            "suggested_trl": trl,
            "suggested_metrics": metrics,
            "raw_excerpt": extracted_text[:2000],
        },
    }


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



def submit_created_matching_job(db: Session, run_id: str) -> Literal["submitted", "retryable"]:
    """Return dispatch status without losing an already committed created record.

    The dispatch service persists retryable before raising HTTP 503. Other
    failures must still surface instead of being misreported as retryable.
    """
    try:
        submit_matching_job(db, run_id)
    except HTTPException as exc:
        if exc.status_code != 503:
            raise
        return "retryable"
    return "submitted"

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

    # Avoid accepting taxonomy values that cannot be persisted correctly.
    _validate_enum_list("application_scenario", request.application_scenarios)
    _validate_enum_list("cooperation_mode", request.cooperation_modes)

    achievement_id = f"ach_user_{uuid4().hex[:12]}"
    run_id = f"run_{uuid4().hex}"

    # OpenAlex records must retain their external identifier; never silently
    # assign a manual_ source_id to an imported record.
    if request.source == "openalex" and (
        not (request.source_id or "").strip()
        or request.source_id.startswith("manual_")
    ):
        raise HTTPException(status_code=422, detail="OpenAlex source_id is required")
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
    # Use the same canonical form for import, create and edit to avoid
    # bypassing DOI uniqueness through a URL/prefix representation.
    doi = normalize_doi(request.doi) if request.doi is not None else None

    achievement_hash = content_hash(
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

        # Persist the optional, multi-valued fields as reviewed user tags.
        # Do not silently drop submitted scenarios or cooperation modes.
        for dimension, codes in (
            ("application_scenario", request.application_scenarios),
            ("cooperation_mode", request.cooperation_modes),
        ):
            for code in codes:
                db.execute(
                    text("""
                        INSERT INTO achievement_tag (
                            tag_id, achievement_id, dimension, code,
                            is_primary, confidence, method, review_status
                        ) VALUES (
                            :tag_id, :achievement_id, :dimension, :code,
                            false, 1.0, 'human', 'pending'
                        )
                    """),
                    {
                        "tag_id": f"tag_{uuid4().hex[:12]}",
                        "achievement_id": achievement_id,
                        "dimension": dimension,
                        "code": code,
                    },
                )

        # achievement_extraction requires extraction_run_id referencing
        # pipeline_run. Create its provenance record in this transaction.
        # No record is required when both optional values are omitted.
        extraction_values = {}
        if request.trl is not None:
            extraction_values["trl"] = request.trl
        if request.key_metrics:
            extraction_values["key_metrics"] = request.key_metrics
        if extraction_values:
            _save_achievement_extraction(
                db, achievement_id, {"dataset_version": "v0.1.2"},
                extraction_values, provenance="manual_create",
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

    dispatch_status = submit_created_matching_job(db, run_id)

    return {
        "code": 0,
        "message": "success",
        "data": {
            "achievement_id": achievement_id,
            "run_id": run_id,
            "dispatch_status": dispatch_status,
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

        # Insert pending matching dispatch via the shared helper.
        insert_match_dispatch(
            db=db,
            run_id=run_id,
            object_type="demand",
            object_id=demand_id,
            user_id=user["user_id"],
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

    # Submission failure does not invalidate the already committed record.
    dispatch_status = submit_created_matching_job(db, run_id)

    return {
        "code": 0,
        "message": "success",
        "data": {
            "demand_id": demand_id,
            "run_id": run_id,
            "dispatch_status": dispatch_status,
        },
    }


# ---------- S-19: Edit achievement ----------

@router.put(
    "/achievements/{achievement_id}",
    response_model=AchievementUpdateResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
def update_achievement(
    achievement_id: str,
    request: AchievementUpdateRequest,
    db: Session = Depends(get_db),
    user: dict = Depends(require_role("researcher")),
):
    changes = request.model_dump(exclude_unset=True)

    if not changes:
        raise HTTPException(
            status_code=422,
            detail="At least one field must be provided",
        )

    if any(value is None for value in changes.values()):
        raise HTTPException(
            status_code=422,
            detail="Edited fields cannot be null",
        )

    if "doi" in changes:
        changes["doi"] = normalize_doi(changes["doi"])

    if "primary_tech_field" in changes:
        validate_tech_field(changes["primary_tech_field"])
    for key, dim in (("application_scenarios", "application_scenario"),
                     ("cooperation_modes", "cooperation_mode")):
        if key in changes:
            _validate_enum_list(dim, changes[key])

    try:
        # 1. Lock and retrieve the original record
        record = db.execute(
            text("""
                SELECT publisher_user_id,
                       title_original,
                       abstract_original,
                       doi,
                       source_id,
                       source,
                       source_url,
                       publication_year,
                       type,
                       language,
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

        if record["publisher_user_id"] != user["user_id"]:
            raise HTTPException(
                status_code=403,
                detail="You do not own this achievement",
            )

        # Validate the merged abstract, not just a newly supplied abstract:
        # existing records may predate the current 30-character minimum.
        merged_abstract = changes.get("abstract_original", record["abstract_original"])
        if not isinstance(merged_abstract, str) or len(merged_abstract.strip()) < 30:
            raise HTTPException(status_code=422, detail="Abstract must contain at least 30 characters")

        # When switching to OpenAlex, require an external source_id; never
        # reuse a generated manual_ identifier for that source.
        effective_source = changes.get("source", record.get("source"))
        effective_source_id = changes.get("source_id", record.get("source_id"))
        if effective_source == "openalex" and (
            not isinstance(effective_source_id, str)
            or not effective_source_id.strip()
            or effective_source_id.startswith("manual_")
        ):
            raise HTTPException(status_code=422, detail="OpenAlex source_id is required")

        # A no-op edit must not invalidate matches or create a Celery job.
        changed = changed_edit_fields(
            db, "achievement", achievement_id, record, changes
        )
        if not changed:
            db.rollback()  # Release the SELECT ... FOR UPDATE lock.
            return {"code": 0, "message": "success", "data": {
                "achievement_id": achievement_id, "run_id": None,
            }}
        core_changed = bool(ACHIEVEMENT_CORE_FIELDS & changed.keys())

        # 2. Merge updated and existing values
        title = changes.get(
            "title_original", record["title_original"]
        )
        abstract = changes.get(
            "abstract_original", record["abstract_original"]
        )

        content = "|".join([
            title.strip(),
            abstract.strip(),
            changes.get("doi", record.get("doi")) or "",
            changes.get("source_id", record.get("source_id")) or "",
        ])
        content_hash = hashlib.sha256(
            content.encode("utf-8")
        ).hexdigest()

        # 3. Update achievement
        db.execute(
            text("""
                UPDATE achievement
                SET title_original = :title,
                    abstract_original = :abstract,
                    content_hash = :content_hash,
                    updated_at = now()
                WHERE achievement_id = :achievement_id
            """),
            {
                "achievement_id": achievement_id,
                "title": title,
                "abstract": abstract,
                "content_hash": content_hash,
            },
        )

        # Apply metadata-only updates. SQL column names come from a fixed whitelist.
        metadata_updates = {k: v for k, v in changed.items()
                            if k in ACHIEVEMENT_METADATA_FIELDS}
        if metadata_updates:
            assignments = ", ".join(f"{key} = :{key}" for key in metadata_updates)
            db.execute(text(
                f"UPDATE achievement SET {assignments}, updated_at = now() "
                "WHERE achievement_id = :achievement_id"
            ), {"achievement_id": achievement_id, **metadata_updates})

        for key, dim in (("application_scenarios", "application_scenario"),
                         ("cooperation_modes", "cooperation_mode")):
            if key in changed:
                _replace_achievement_dimension(db, achievement_id, dim, changed[key])

        # When TRL / metrics are changed, preserve extraction FK provenance.
        extraction_previous = _load_edit_related_values(
            db, "achievement", achievement_id,
            {"trl": None, "key_metrics": None}
        ) if {"trl", "key_metrics"}.intersection(changed) else {}
        _save_achievement_extraction(
            db, achievement_id, {**dict(record), **extraction_previous}, changed
        )

        # 4. Update primary technology field if requested
        if "primary_tech_field" in changed:
            update_primary_tag(
                db,
                "achievement_tag",
                "achievement_id",
                achievement_id,
                changes["primary_tech_field"],
            )

        # 5. Requeue only for actual changes to core matching fields.
        run_id = (
            invalidate_and_enqueue(
                db, "achievement", achievement_id, user["user_id"]
            ) if core_changed else None
        )

        # 6. Commit all changes atomically
        db.commit()

    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Achievement update conflict",
        ) from exc

    except Exception:
        db.rollback()
        raise

    # 7. Submit only after commit, and only when matching inputs changed.
    if run_id is not None:
        submit_matching_job(db, run_id)

    return {
        "code": 0,
        "message": "success",
        "data": {
            "achievement_id": achievement_id,
            "run_id": run_id,
        },
    }


# ---------- S-19: Edit demand ----------

@router.put(
    "/demands/{demand_id}",
    response_model=DemandUpdateResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
def update_demand(
    demand_id: str,
    request: DemandUpdateRequest,
    db: Session = Depends(get_db),
    user: dict = Depends(require_role("enterprise")),
):
    changes = request.model_dump(exclude_unset=True)

    if not changes:
        raise HTTPException(
            status_code=422,
            detail="At least one field must be provided",
        )

    if any(value is None for value in changes.values()):
        raise HTTPException(
            status_code=422,
            detail="Edited fields cannot be null",
        )

    if "primary_tech_field" in changes:
        validate_tech_field(changes["primary_tech_field"])
    for key, dim in (("application_scenarios", "application_scenario"),
                     ("cooperation_modes", "cooperation_mode")):
        if key in changes:
            _validate_enum_list(dim, changes[key])

    try:
        # 1. Lock and retrieve original demand
        record = db.execute(
            text("""
                SELECT publisher_user_id,
                       title,
                       pain_point,
                       expected_solution,
                       required_trl,
                       budget_range,
                       timeline,
                       technical_metrics,
                       cooperation_modes,
                       application_scenarios,
                       region,
                       valid_until
                FROM demand
                WHERE demand_id = :demand_id
                FOR UPDATE
            """),
            {"demand_id": demand_id},
        ).mappings().first()

        if record is None:
            raise HTTPException(
                status_code=404,
                detail="Demand not found",
            )

        if record["publisher_user_id"] != user["user_id"]:
            raise HTTPException(
                status_code=403,
                detail="You do not own this demand",
            )

        changed = changed_edit_fields(
            db, "demand", demand_id, record, changes
        )
        if not changed:
            db.rollback()  # Release the SELECT ... FOR UPDATE lock.
            return {"code": 0, "message": "success", "data": {
                "demand_id": demand_id, "run_id": None,
            }}
        core_changed = bool(DEMAND_CORE_FIELDS & changed.keys())

        # 2. Merge updated and existing values
        title = changes.get("title", record["title"])
        pain_point = changes.get(
            "pain_point", record["pain_point"]
        )
        expected_solution = changes.get(
            "expected_solution", record["expected_solution"]
        )
        required_trl = changes.get(
            "required_trl", record["required_trl"]
        )

        content = "|".join([
            title.strip(),
            pain_point.strip(),
            expected_solution.strip(),
        ])
        content_hash = hashlib.sha256(
            content.encode("utf-8")
        ).hexdigest()

        # 3. Update the core columns only when core content changed.
        if core_changed:
            db.execute(
                text("""
                UPDATE demand
                SET title = :title,
                    pain_point = :pain_point,
                    expected_solution = :expected_solution,
                    required_trl = :required_trl,
                    content_hash = :content_hash,
                    updated_at = now()
                WHERE demand_id = :demand_id
            """),
            {
                "demand_id": demand_id,
                "title": title,
                "pain_point": pain_point,
                "expected_solution": expected_solution,
                "required_trl": required_trl,
                "content_hash": content_hash,
            },
        )

        # Persist non-core metadata and JSONB inputs, plus changed core JSONB
        # metrics/scenarios. Column names are from the fixed request schema.
        secondary = {k: v for k, v in changed.items()
                     if k in DEMAND_NON_CORE_FIELDS or k in DEMAND_JSON_FIELDS}
        if secondary:
            assignments = ", ".join(
                f"{key} = CAST(:{key} AS jsonb)" if key in DEMAND_JSON_FIELDS
                else f"{key} = :{key}" for key in secondary
            )
            values = {
                k: json.dumps(v, ensure_ascii=False) if k in DEMAND_JSON_FIELDS
                else v for k, v in secondary.items()
            }
            db.execute(
                text(f"UPDATE demand SET {assignments}, updated_at = now() "
                     "WHERE demand_id = :demand_id"),
                {"demand_id": demand_id, **values},
            )

        # 4. Update primary technology field if requested
        if "primary_tech_field" in changed:
            update_primary_tag(
                db,
                "demand_tag",
                "demand_id",
                demand_id,
                changes["primary_tech_field"],
            )

            db.execute(
                text("""
                    UPDATE demand
                    SET tech_fields = CAST(:tech_fields AS jsonb)
                    WHERE demand_id = :demand_id
                """),
                {
                    "demand_id": demand_id,
                    "tech_fields": json.dumps(
                        [changes["primary_tech_field"]]
                    ),
                },
            )

        # 5. Only changed core matching fields require recomputation.
        run_id = (
            invalidate_and_enqueue(
                db, "demand", demand_id, user["user_id"]
            ) if core_changed else None
        )

        # 6. Commit the transaction
        db.commit()

    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Demand update conflict",
        ) from exc

    except Exception:
        db.rollback()
        raise

    # 7. Trigger matching after commit only for core changes.
    if run_id is not None:
        submit_matching_job(db, run_id)

    return {
        "code": 0,
        "message": "success",
        "data": {
            "demand_id": demand_id,
            "run_id": run_id,
        },
    }
