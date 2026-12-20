"""在线抽取 + 向量化（S-18 交付②）：新建/编辑对象落库后补齐标签/TRL/画像/向量。

供 `backend/tasks.py` 的 Celery 任务在 `matching_b2` 之前调用：
  - achievement：复用 `scripts/data/extract_labels.py` 的 LLM 抽取，落库
    `achievement_tag`（次标签，跳过 API 已写的主 tech_field）、`achievement_extraction`、
    `achievement_text`（中文能力画像），再向量化画像写入 `embedding`。
  - demand：合成 need_profile 文本后向量化写入 `embedding`（需求标签/TRL 由用户表单提供，
    无需 LLM 抽取）。

全部写入为幂等 UPSERT，可重复执行；`extraction_run_id` 关联 `pipeline_run(run_id)`。
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_DATA_SCRIPT_DIR = _ROOT / "scripts" / "data"
for _p in (str(_ROOT), str(_DATA_SCRIPT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from scripts.common.llm_client import DashScopeClient, text_hash  # noqa: E402
from scripts.data import extract_labels  # noqa: E402

EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "qwen3.7-text-embedding-flash")
EMBEDDING_DIM = 1024


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _vector_text(vector: list[float]) -> str:
    return "[" + ",".join(str(float(x)) for x in vector) + "]"


# ---------------------------------------------------------------------------
# 幂等落库
# ---------------------------------------------------------------------------
def _upsert_tag(conn, tag: dict) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO achievement_tag
                (tag_id, achievement_id, dimension, code, is_primary, confidence,
                 evidence, method, model, prompt_version, review_status, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (achievement_id, dimension, code) DO UPDATE SET
                is_primary = EXCLUDED.is_primary,
                confidence = EXCLUDED.confidence,
                evidence = EXCLUDED.evidence,
                review_status = EXCLUDED.review_status,
                created_at = EXCLUDED.created_at
            """,
            (
                tag["tag_id"], tag["achievement_id"], tag["dimension"], tag["code"],
                tag["is_primary"], tag["confidence"], tag.get("evidence"),
                tag["method"], tag["model"], tag["prompt_version"],
                tag["review_status"], tag["created_at"],
            ),
        )


def _upsert_extraction(conn, ext: dict) -> None:
    """写入 LLM 抽取结果；用户手工维护过的 TRL / 关键指标不被覆盖（S-21 DEF-03）。

    人工值来自 `publishing._save_achievement_extraction`（创建/编辑时落库，`model='human'`）。
    已有行是人工行时保留 `trl` / `trl_confidence` / `trl_evidence` / `key_metrics` 与
    `model` / `prompt_version` 来源标记（标记保留后，后续每次刷新都不会再覆盖），
    其余字段（材料体系、工艺、原始输出等）仍由 LLM 更新。口径与 §2.2.2 的人工标签一致。
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO achievement_extraction
                (extraction_id, achievement_id, material_system, key_metrics, process,
                 trl, trl_confidence, trl_evidence, ip_status, extraction_run_id,
                 model, prompt_version, raw_output, review_status, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (achievement_id) DO UPDATE SET
                material_system = EXCLUDED.material_system,
                key_metrics = CASE WHEN achievement_extraction.model = 'human'
                    THEN achievement_extraction.key_metrics
                    ELSE EXCLUDED.key_metrics END,
                process = EXCLUDED.process,
                trl = CASE WHEN achievement_extraction.model = 'human'
                    THEN achievement_extraction.trl
                    ELSE EXCLUDED.trl END,
                trl_confidence = CASE WHEN achievement_extraction.model = 'human'
                    THEN achievement_extraction.trl_confidence
                    ELSE EXCLUDED.trl_confidence END,
                trl_evidence = CASE WHEN achievement_extraction.model = 'human'
                    THEN achievement_extraction.trl_evidence
                    ELSE EXCLUDED.trl_evidence END,
                ip_status = EXCLUDED.ip_status,
                extraction_run_id = EXCLUDED.extraction_run_id,
                model = CASE WHEN achievement_extraction.model = 'human'
                    THEN achievement_extraction.model
                    ELSE EXCLUDED.model END,
                prompt_version = CASE WHEN achievement_extraction.model = 'human'
                    THEN achievement_extraction.prompt_version
                    ELSE EXCLUDED.prompt_version END,
                raw_output = EXCLUDED.raw_output,
                review_status = EXCLUDED.review_status,
                created_at = EXCLUDED.created_at
            """,
            (
                ext["extraction_id"], ext["achievement_id"], ext["material_system"],
                json.dumps(ext.get("key_metrics") or [], ensure_ascii=False),
                json.dumps(ext.get("process") or [], ensure_ascii=False),
                ext.get("trl"), ext.get("trl_confidence"), ext.get("trl_evidence"),
                ext.get("ip_status"), ext["extraction_run_id"], ext["model"],
                ext["prompt_version"],
                json.dumps(ext.get("raw_output"), ensure_ascii=False)
                if ext.get("raw_output") is not None else None,
                ext["review_status"], ext["created_at"],
            ),
        )


def _upsert_profile(conn, profile: dict) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO achievement_text
                (text_id, achievement_id, text_type, language, text, method,
                 model, prompt_version, text_hash, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (achievement_id, text_type, language) DO UPDATE SET
                text = EXCLUDED.text,
                model = EXCLUDED.model,
                prompt_version = EXCLUDED.prompt_version,
                text_hash = EXCLUDED.text_hash,
                created_at = EXCLUDED.created_at
            """,
            (
                profile["text_id"], profile["achievement_id"], profile["text_type"],
                profile["language"], profile["text"], profile["method"],
                profile["model"], profile["prompt_version"], profile["text_hash"],
                profile["created_at"],
            ),
        )


def _upsert_embedding(
    conn, object_type: str, object_id: str, text_type: str, vector: list[float],
    th: str, dataset_version: str,
) -> None:
    embedding_id = f"emb_{object_type}_{object_id}_{text_type}"
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO embedding
                (embedding_id, object_type, object_id, text_type, model, dim,
                 text_hash, vector, dataset_version, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s::vector, %s, %s)
            ON CONFLICT (embedding_id) DO UPDATE SET
                text_hash = EXCLUDED.text_hash,
                model = EXCLUDED.model,
                dim = EXCLUDED.dim,
                "vector" = EXCLUDED."vector",
                dataset_version = EXCLUDED.dataset_version,
                created_at = EXCLUDED.created_at
            """,
            (
                embedding_id, object_type, object_id, text_type,
                EMBEDDING_MODEL, EMBEDDING_DIM, th, _vector_text(vector),
                dataset_version, _now_utc(),
            ),
        )


# ---------------------------------------------------------------------------
# 编辑后是否需要重跑前置步骤
# ---------------------------------------------------------------------------
def needs_refresh(conn, object_type: str, object_id: str) -> bool:
    """源文本在最近一次向量化之后被改过（编辑触发重算）时返回 True。

    判据：`achievement.updated_at` / `demand.updated_at` 晚于该对象
    `capability_profile` / `need_profile` 向量的 `created_at`。
    没有行、没有向量或比较失败时返回 False（由调用方按缺向量另行判定）。
    """
    table, id_column, text_type = (
        ("achievement", "achievement_id", "capability_profile")
        if object_type == "achievement"
        else ("demand", "demand_id", "need_profile")
    )
    sql = f"""
        SELECT o.updated_at, e.created_at
        FROM {table} AS o
        LEFT JOIN embedding AS e
               ON e.object_type = %s
              AND e.object_id = o.{id_column}
              AND e.text_type = %s
              AND e.model = %s
              AND e.dim = %s
        WHERE o.{id_column} = %s
        ORDER BY e.created_at DESC
        LIMIT 1
    """
    try:
        with conn.cursor() as cur:
            cur.execute(sql, (object_type, text_type, EMBEDDING_MODEL, EMBEDDING_DIM, object_id))
            row = cur.fetchone()
        if not row:
            return False
        updated_at, embedded_at = row
        if updated_at is None or embedded_at is None:
            return False
        return updated_at > embedded_at
    except Exception:  # noqa: BLE001 —— 判定失败不阻断匹配
        return False


# ---------------------------------------------------------------------------
# 抽取（extracting）
# ---------------------------------------------------------------------------
def _read_achievement(conn, achievement_id: str) -> dict | None:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT title_original, abstract_original, type, venue, publication_year,
                   keywords, topics
            FROM achievement
            WHERE achievement_id = %s
            """,
            (achievement_id,),
        )
        row = cur.fetchone()
    if row is None:
        return None
    title, abstract, type_, venue, year, keywords, topics = row
    return {
        "achievement_id": achievement_id,
        "type": type_,
        "title_original": title,
        "abstract_original": abstract or "",
        "venue": venue,
        "publication_year": year,
        "keywords": keywords or [],
        "topics": topics or [],
    }


def _read_demand(conn, demand_id: str) -> dict | None:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT title, pain_point, expected_solution, technical_metrics
            FROM demand
            WHERE demand_id = %s
            """,
            (demand_id,),
        )
        row = cur.fetchone()
    if row is None:
        return None
    title, pain_point, expected_solution, metrics = row
    return {
        "demand_id": demand_id,
        "title": title,
        "pain_point": pain_point,
        "expected_solution": expected_solution,
        "technical_metrics": metrics or [],
    }


def _compose_need_profile(demand: dict) -> str:
    parts: list[str] = []
    for key in ("title", "pain_point", "expected_solution"):
        value = (demand.get(key) or "").strip()
        if value:
            parts.append(value)
    metrics = demand.get("technical_metrics")
    if isinstance(metrics, list):
        for m in metrics:
            if isinstance(m, dict):
                seg = " ".join(str(m.get(k, "")) for k in ("name", "value", "unit") if m.get(k))
                if seg.strip():
                    parts.append(seg.strip())
    return "。".join(parts)


def _human_tag_keys(conn, achievement_id: str) -> set[tuple[str, str]]:
    """用户手工指定过的标签 (dimension, code)；Worker 不覆盖、不降级这些标签。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT dimension, code FROM achievement_tag WHERE achievement_id = %s AND method = 'human'",
            (achievement_id,),
        )
        return {(row[0], row[1]) for row in cur.fetchall()}


def _extract_achievement(conn, achievement_id: str, dataset_version: str, run_id: str) -> tuple[str, str]:
    ach = _read_achievement(conn, achievement_id)
    if ach is None:
        raise LookupError(f"achievement {achievement_id} 不存在")

    client = DashScopeClient()
    normalized, raw, _needs_review, _retries, _reasons = extract_labels.extract_one(
        client, ach, model=client.chat_model, max_field_retries=2
    )
    labeled, profile, _ = extract_labels.build_records(
        ach, normalized, raw, model=client.chat_model,
        dataset_version=dataset_version, run_id=run_id,
    )

    # 次标签：跳过用户手工标签（含主 tech_field）与 LLM 主 tech_field，只补充 LLM 次标签。
    human_keys = _human_tag_keys(conn, achievement_id)
    for tag in labeled["tags"]:
        if (tag["dimension"], tag["code"]) in human_keys:
            continue  # 不覆盖/降级用户手工标签（主 tech_field、手工场景、手工合作模式）
        if tag["dimension"] == "tech_field" and tag["is_primary"]:
            continue  # 不写 LLM 主 tech_field（以用户主方向为准）
        _upsert_tag(conn, tag)

    _upsert_extraction(conn, labeled["extraction"])

    if profile:
        _upsert_profile(conn, profile)
        return profile["text"], "capability_profile"

    # 画像缺失兜底：用标题+摘要作向量文本，保证仍可匹配（review_status 已标 needs_review）。
    fallback = " ".join(p for p in (ach["title_original"], ach["abstract_original"]) if p).strip()
    return fallback or ach["title_original"] or "unknown", "capability_profile"


def extract_object(conn, object_type: str, object_id: str, dataset_version: str, run_id: str) -> tuple[str, str]:
    """extracting 步骤：返回待向量化的 (text, text_type)。"""
    if object_type == "achievement":
        return _extract_achievement(conn, object_id, dataset_version, run_id)
    demand = _read_demand(conn, object_id)
    if demand is None:
        raise LookupError(f"demand {object_id} 不存在")
    return _compose_need_profile(demand), "need_profile"


# ---------------------------------------------------------------------------
# 向量化（embedding）
# ---------------------------------------------------------------------------
def embed_object(conn, object_type: str, object_id: str, text: str, text_type: str, dataset_version: str) -> None:
    """embedding 步骤：1024 维向量写入 embedding。"""
    client = DashScopeClient()
    api_text_type = "document" if object_type == "achievement" else "query"
    vectors = client.embed_texts([text], text_type=api_text_type)
    if not vectors:
        raise RuntimeError(f"embedding 返回空：{object_type} {object_id}")
    _upsert_embedding(conn, object_type, object_id, text_type, vectors[0], text_hash(text), dataset_version)
