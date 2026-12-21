"""从 PostgreSQL（含 pgvector）加载匹配输入，替代 `data/processed/*.jsonl`。

背景：`backend/tasks.py` 原先在运行时读取 v0.1.2 的 labels / profiles / embeddings /
demands JSONL；新发布的对象不在这些文件里，导致「发布后匹配」无法对新对象工作。
本模块把同一份数据从开发演示库的 `achievement_tag` / `achievement_extraction` /
`achievement` / `achievement_text` / `demand` / `embedding` 表读出来，返回与
`b2_matcher.load_*`、`p1_rerank` 完全一致的内存结构，从而彻底脱离 JSONL 运行时强依赖。

向量：`embedding.vector` 为 pgvector `vector(1024)`，本仓库未引入 pgvector Python 包，
因此用 `vector::text` 读回字符串再解析为 `list[float]`。同一 `(object_type, object_id,
text_type, model)` 在文本变更后可能有多行（不同 text_hash），`DISTINCT ON (object_id)`
按 `created_at DESC` 取最新一条。

可见性过滤（契约 §3.4，TODO）：需求侧已按 `status='active'` 过滤。成果侧暂不做
`clean_status='published'` / `review_status IN ('approved','pending')` 过滤——v0.1.2
存量成果的 clean_status 仍是 pipeline 态（cleaned/labeled/embedded），且存在 needs_review
存量，直接加该过滤会误排除存量并破坏「编辑重算 / 演示」。待 §3.7 管理员审核上线后，
按当时成果的 clean_status / review_status 口径补上。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(_ROOT), str(_ROOT / "scripts" / "data")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "qwen3.7-text-embedding-flash")
EMBEDDING_DIM = 1024
ACH_TEXT_TYPE = "capability_profile"
DEMAND_TEXT_TYPE = "need_profile"
PROFILE_TEXT_TYPE = "capability_profile_zh"


def _dsn() -> str:
    dsn = os.getenv("DATABASE_URL", "").strip()
    if not dsn:
        raise RuntimeError("DATABASE_URL 未设置；match_loader 需要可读数据库")
    return dsn


def connect():
    """建立一条 psycopg3 连接（调用方负责 close）。"""
    import psycopg  # 延迟导入，避免 worker 启动时强依赖

    return psycopg.connect(_dsn(), connect_timeout=5)


def _parse_vector(text: str) -> list[float]:
    inner = (text or "").strip().strip("[]")
    if not inner:
        return []
    return [float(item) for item in inner.split(",")]


# ---------------------------------------------------------------------------
# 各表加载（返回与 b2_matcher / p1_rerank 相同的形状）
# ---------------------------------------------------------------------------
def load_achievement_primary(conn) -> dict[str, dict]:
    """成果 primary tech_field：{achievement_id: {"code", "confidence"}}。"""
    primary: dict[str, dict] = {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT achievement_id, code, confidence
            FROM achievement_tag
            WHERE dimension = 'tech_field' AND is_primary = true
            """
        )
        for achievement_id, code, confidence in cur.fetchall():
            if not code:
                continue
            primary[achievement_id] = {"code": code, "confidence": confidence}
    return primary


def load_achievement_trl(conn) -> dict[str, int | None]:
    """成果 TRL：{achievement_id: trl}（缺抽取记录时为 None）。"""
    trl: dict[str, int | None] = {}
    with conn.cursor() as cur:
        cur.execute("SELECT achievement_id, trl FROM achievement_extraction")
        for achievement_id, value in cur.fetchall():
            trl[achievement_id] = value
    return trl


def load_vectors(
    conn,
    object_type: str,
    text_type: str,
    *,
    model: str = EMBEDDING_MODEL,
    dim: int = EMBEDDING_DIM,
) -> dict[str, list[float]]:
    """按 object_type/text_type/model/dim 读回向量；同一对象取最新 text_hash。"""
    vecs: dict[str, list[float]] = {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT ON (object_id) object_id, vector::text AS vector_text
            FROM embedding
            WHERE object_type = %s AND text_type = %s AND model = %s AND dim = %s
            ORDER BY object_id, created_at DESC
            """,
            (object_type, text_type, model, dim),
        )
        for object_id, vector_text in cur.fetchall():
            vecs[object_id] = _parse_vector(vector_text)
    return vecs


def load_demands(conn) -> list[dict]:
    """需求列表（仅 active）；JSONB 字段由 psycopg 自动解码为 Python list/dict。"""
    demands: list[dict] = []
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT demand_id, title, pain_point, expected_solution,
                   technical_metrics, cooperation_modes, required_trl,
                   tech_fields, application_scenarios, is_simulated
            FROM demand
            WHERE status = 'active'
            """
        )
        columns = [d[0] for d in cur.description]
        for row in cur.fetchall():
            demands.append(dict(zip(columns, row)))
    return demands


def load_labels(conn) -> dict[str, dict]:
    """成果标签 + 抽取：{achievement_id: {achievement_id, tags, extraction}}。

    tags 来自 achievement_tag；extraction 来自 achievement_extraction。二者形状与
    `achievements_labeled_<version>.jsonl` 单条记录一致，供 `p1_rerank._achievement_context`
    直接消费。
    """
    labels: dict[str, dict] = {}

    def _rec(achievement_id: str) -> dict:
        return labels.setdefault(
            achievement_id,
            {"achievement_id": achievement_id, "tags": [], "extraction": {}},
        )

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT achievement_id, dimension, code, is_primary, confidence, evidence
            FROM achievement_tag
            """
        )
        for achievement_id, dimension, code, is_primary, confidence, evidence in cur.fetchall():
            _rec(achievement_id)["tags"].append(
                {
                    "dimension": dimension,
                    "code": code,
                    "is_primary": is_primary,
                    "confidence": confidence,
                    "evidence": evidence,
                }
            )
        cur.execute(
            """
            SELECT achievement_id, trl, trl_confidence, ip_status, material_system, key_metrics
            FROM achievement_extraction
            """
        )
        for (
            achievement_id,
            trl,
            trl_confidence,
            ip_status,
            material_system,
            key_metrics,
        ) in cur.fetchall():
            _rec(achievement_id)["extraction"] = {
                "trl": trl,
                "trl_confidence": trl_confidence,
                "ip_status": ip_status,
                "material_system": material_system,
                "key_metrics": key_metrics or [],
            }
    return labels


def load_profiles(conn) -> dict[str, dict]:
    """成果中文能力画像：{achievement_id: {achievement_id, text}}。"""
    profiles: dict[str, dict] = {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT achievement_id, text
            FROM achievement_text
            WHERE text_type = %s
            """,
            (PROFILE_TEXT_TYPE,),
        )
        for achievement_id, text in cur.fetchall():
            profiles[achievement_id] = {"achievement_id": achievement_id, "text": text}
    return profiles


def load_achievements(conn) -> dict[str, dict]:
    """成果原始标题/摘要及重排元数据：{achievement_id: {...}}。"""
    achievements: dict[str, dict] = {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT achievement_id, title_original, abstract_original,
                   type, doi, publication_year, cited_by_count,
                   topics, keywords, countries, institutions, is_simulated
            FROM achievement
            """
        )
        columns = [d[0] for d in cur.description]
        for row in cur.fetchall():
            item = dict(zip(columns, row))
            achievements[item["achievement_id"]] = item
    return achievements


def load_matching_inputs(conn=None) -> dict:
    """一次性加载 B2 + P1 所需的全部匹配输入。

    返回：
      ach_primary / ach_trl / ach_vectors / demand_vectors / demands（list）/
      labels / profiles / achievements
    """
    owns = conn is None
    conn = conn or connect()
    try:
        return {
            "ach_primary": load_achievement_primary(conn),
            "ach_trl": load_achievement_trl(conn),
            "ach_vectors": load_vectors(conn, "achievement", ACH_TEXT_TYPE),
            "demand_vectors": load_vectors(conn, "demand", DEMAND_TEXT_TYPE),
            "demands": load_demands(conn),
            "labels": load_labels(conn),
            "profiles": load_profiles(conn),
            "achievements": load_achievements(conn),
        }
    finally:
        if owns:
            conn.close()
