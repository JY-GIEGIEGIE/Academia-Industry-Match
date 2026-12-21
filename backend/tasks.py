#!/usr/bin/env python3
"""Celery 匹配任务（S-10）：B2 匹配 + P1 精排，幂等写 match_score，状态写 pipeline_run。

幂等：任务一开始连本地测试库（DATABASE_URL）查 match_score，非失效的 match_id 跳过插入；
      插入用 ON CONFLICT (match_id) DO UPDATE 覆盖分数/明细并清 is_stale（契约 §2.2.3）。
状态：pipeline_run.status 启动写 running，结束写 success（P1 全部成功）或 partial（P1 失败回退 B2）；
      进度字段 step/progress/step_message 写入 config（契约 §3.3）。

依赖迁移 0003（match_score.risk/evidence 可空）；B2 阶段 risk/evidence 为 NULL，
model/prompt_version 写 b2 / b2-rule-v1，P1 成功后覆盖为真实精排模型与 Prompt 版本。
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

# 让 `backend.tasks` 无论从哪个 cwd 导入，都能找到 config / scripts.match / scripts.common。
_ROOT = Path(__file__).resolve().parents[1]
_DATA_SCRIPT_DIR = _ROOT / "scripts" / "data"
for _p in (str(_ROOT), str(_DATA_SCRIPT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from backend.db_guard import assert_writable_db
from backend.services import match_loader, online_pipeline
from backend.services.reranker import rerank_matches, reranker_enabled
from backend.worker import celery_app
from scripts.common.llm_client import DashScopeClient
from scripts.match import b2_matcher, p1_rerank

DATASET_VERSION = "v0.1.2"
P1_TOP_K = int(os.getenv("P1_TOP_K", "10"))
logger = logging.getLogger(__name__)

# 契约 §3.3：在线匹配进度映射（queued→extracting→embedding→matching_b2→reranking→matching_p1→done）。
STEP_PROGRESS = {
    "queued": 5,
    "extracting": 25,
    "embedding": 45,
    "matching_b2": 65,
    "reranking": 80,
    "matching_p1": 92,
    "done": 100,
}
STEP_MESSAGE = {
    "queued": "匹配任务已排队，等待 Worker 处理...",
    "extracting": "正在抽取标签、TRL、关键指标与中文能力画像...",
    "embedding": "正在生成 1024 维语义向量并写入向量库...",
    "matching_b2": "正在做标签硬过滤与向量余弦匹配...",
    "reranking": "正在做 S-16 精排...",
    "matching_p1": "正在做 LLM 精排与风险/证据生成...",
    "done": "匹配完成",
}


class MatchObjectNotFound(LookupError):
    """发布对象不在 v0.1.2 匹配输入中；不能静默 success 0。"""


def _now() -> datetime:
    return datetime.now(UTC)


def _step_config(
    object_type: str,
    object_id: str,
    version: str,
    reranker: str,
    step: str,
    retry_of: str | None = None,
) -> dict:
    """组装 pipeline_run.config：进度字段对齐契约 §3.3。"""
    cfg = {
        "object_type": object_type,
        "object_id": object_id,
        "version": version,
        "reranker": reranker,
        "step": step,
        "progress": STEP_PROGRESS[step],
        "step_message": STEP_MESSAGE.get(step, ""),
    }
    if retry_of:
        cfg["retry_of"] = retry_of
    return cfg


def _dsn() -> str:
    dsn = os.getenv("DATABASE_URL", "").strip()
    if not dsn:
        raise RuntimeError("DATABASE_URL 未设置；匹配任务需要可写数据库")
    # 只读保护库在这里被挡住；其余库名不再限制前缀。
    assert_writable_db(dsn)
    return dsn


def _connect():
    import psycopg  # 延迟导入，避免 worker 启动时强依赖

    return psycopg.connect(_dsn(), connect_timeout=5)


# ---------------------------------------------------------------------------
# DB：状态与幂等
# ---------------------------------------------------------------------------
def _set_status(
    run_id: str,
    status: str,
    *,
    input_count: int = 0,
    output_count: int = 0,
    finished_at: datetime | None = None,
    config: dict | None = None,
) -> None:
    """写/更新 pipeline_run（stage=match）；running 时 finished_at 为 NULL。

    config 用 JSONB 合并（pipeline_run.config || EXCLUDED.config）：新值覆盖同名键，
    这次没传的键（如 retry_of）保留。
    """
    config_json = json.dumps(config or {}, ensure_ascii=False)
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO pipeline_run
                (run_id, stage, started_at, finished_at, status, input_count, output_count, config, dataset_version)
            VALUES
                (%s, 'match', %s, %s, %s, %s, %s, %s::jsonb, %s)
            ON CONFLICT (run_id) DO UPDATE
                SET status = EXCLUDED.status,
                    finished_at = EXCLUDED.finished_at,
                    input_count = EXCLUDED.input_count,
                    output_count = EXCLUDED.output_count,
                    config = pipeline_run.config || EXCLUDED.config
            """,
            (
                run_id,
                _now(),
                finished_at,
                status,
                input_count,
                output_count,
                config_json,
                DATASET_VERSION,
            ),
        )


def _existing_match_ids(conn, match_ids: list[str]) -> set[str]:
    if not match_ids:
        return set()
    with conn.cursor() as cur:
        # 只把「未失效」行视为已存在；is_stale=true 需要重算并清 stale（契约 §2.2.3）。
        cur.execute(
            "SELECT match_id FROM match_score WHERE match_id = ANY(%s) AND is_stale = false",
            (match_ids,),
        )
        return {row[0] for row in cur.fetchall()}


def _insert_match(conn, m: dict) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO match_score
                (match_id, achievement_id, demand_id, total_score, tag_score,
                 semantic_score, llm_score, reason, risk, evidence, model,
                 prompt_version, dataset_version, taxonomy_version,
                 embedding_model_version, is_stale, created_at,
                 reranker_score, reranker_model, reranker_version)
            VALUES
                (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (match_id) DO UPDATE SET
                total_score = EXCLUDED.total_score,
                tag_score = EXCLUDED.tag_score,
                semantic_score = EXCLUDED.semantic_score,
                llm_score = EXCLUDED.llm_score,
                reason = EXCLUDED.reason,
                risk = EXCLUDED.risk,
                evidence = EXCLUDED.evidence,
                model = EXCLUDED.model,
                prompt_version = EXCLUDED.prompt_version,
                reranker_score = EXCLUDED.reranker_score,
                reranker_model = EXCLUDED.reranker_model,
                reranker_version = EXCLUDED.reranker_version,
                is_stale = false,
                created_at = EXCLUDED.created_at
            """,
            (
                m["match_id"], m["achievement_id"], m["demand_id"], m["total_score"],
                m["tag_score"], m["semantic_score"], m.get("llm_score"), m["reason"],
                json.dumps(m.get("risk"), ensure_ascii=False) if m.get("risk") is not None else None,
                json.dumps(m.get("evidence"), ensure_ascii=False) if m.get("evidence") is not None else None,
                m.get("model"), m.get("prompt_version"), m.get("dataset_version"),
                m.get("taxonomy_version"), m.get("embedding_model_version"),
                m.get("is_stale", False), m.get("created_at", _now()),
                m.get("reranker_score"), m.get("reranker_model"),
                m.get("reranker_version"),
            ),
        )


# ---------------------------------------------------------------------------
# B2 + P1 编排
# ---------------------------------------------------------------------------
def _compute_b2_matches(inputs: dict, object_type: str, object_id: str, version: str) -> list[dict]:
    ach_primary = inputs["ach_primary"]
    ach_trl = inputs["ach_trl"]
    ach_vectors = inputs["ach_vectors"]
    demand_vectors = inputs["demand_vectors"]
    demands = inputs["demands"]

    if object_type == "demand":
        demand = next((d for d in demands if d.get("demand_id") == object_id), None)
        if demand is None:
            raise MatchObjectNotFound(f"需求不存在于 {version} 匹配输入：{object_id}")
        if object_id not in demand_vectors:
            raise MatchObjectNotFound(f"需求缺少 {version} 向量：{object_id}")
        return b2_matcher.match_demand(
            demand, list(ach_primary), ach_primary, ach_vectors, ach_trl,
            demand_vectors.get(object_id), dataset_version=version,
        )

    if object_id not in ach_primary:
        raise MatchObjectNotFound(f"成果不存在于 {version} 匹配输入：{object_id}")
    if object_id not in ach_vectors:
        raise MatchObjectNotFound(f"成果缺少 {version} 向量：{object_id}")

    # achievement：与全量需求逐一匹配
    matches: list[dict] = []
    for demand in demands:
        matches.extend(
            b2_matcher.match_demand(
                demand, [object_id], ach_primary, ach_vectors, ach_trl,
                demand_vectors.get(demand.get("demand_id")), dataset_version=version,
            )
        )
    return matches


def _p1_rerank(inputs: dict, matches: list[dict], top_k: int = P1_TOP_K) -> bool:
    """仅对新增候选的 Top-K 做 P1；返回是否发生失败（True=有回退 B2）。"""
    if not matches:
        return False
    demands = {d.get("demand_id"): d for d in inputs["demands"] if d.get("demand_id")}
    labels = inputs["labels"]
    profiles = inputs["profiles"]
    achievements = inputs["achievements"]
    try:
        client = DashScopeClient()
        model = client.chat_model
    except Exception as exc:  # noqa: BLE001 —— 无法初始化客户端 → 整体 P1 回退
        print(f"[P1] 初始化失败，整体回退 B2：{exc}", file=sys.stderr)
        return True

    ranked = sorted(
        enumerate(matches),
        key=lambda item: (-float(item[1].get("total_score") or 0), item[1].get("match_id") or ""),
    )
    selected_indexes = {index for index, _ in ranked[: max(0, top_k)]}

    p1_failed = False
    for i, m in enumerate(matches):
        if i not in selected_indexes:
            continue
        demand = demands.get(m.get("demand_id"))
        ach_label = labels.get(m.get("achievement_id"))
        if demand is None or ach_label is None:
            p1_failed = True
            continue
        dctx = p1_rerank._demand_context(demand)
        actx = p1_rerank._achievement_context(
            ach_label,
            profiles.get(m.get("achievement_id")),
            achievements.get(m.get("achievement_id")),
        )
        matches[i], ok = p1_rerank.rerank_one(
            client, m, dctx, actx, model=model, prompt_version=p1_rerank.PROMPT_VERSION
        )
        if not ok:
            p1_failed = True
    return p1_failed


def _online_refresh_needed(object_type: str, object_id: str) -> bool:
    """目标已有向量，但源文本在向量化之后被编辑过时返回 True。

    判定异常一律按「不需要」处理，不阻断匹配。
    """
    try:
        with _connect() as conn:
            return online_pipeline.needs_refresh(conn, object_type, object_id)
    except Exception:  # noqa: BLE001
        logger.exception("online refresh detection failed: %s %s", object_type, object_id)
        return False


def _run_match(
    object_type: str,
    object_id: str,
    run_id: str | None,
    version: str,
    retry_of: str | None = None,
) -> dict:
    run_id = run_id or f"match-{object_type}-{object_id}-{_now():%Y%m%d%H%M%S}"
    _set_status(
        run_id,
        "running",
        config=_step_config(object_type, object_id, version, "disabled", "queued", retry_of),
    )
    try:
        # 从 PostgreSQL（含 pgvector）加载目标与异侧全量数据，不再依赖 JSONL。
        inputs = match_loader.load_matching_inputs()

        # 自动判定：对象「已知」但缺向量（新建/尚未抽取），或已有向量但源文本在向量化后
        # 被编辑过（编辑触发重算）→ 先在线抽取 + 向量化，再重新加载继续匹配。
        # 完全未知的对象不做抽取，交给 _compute_b2_matches 报 MatchObjectNotFound。
        if object_type == "achievement":
            known = object_id in inputs.get("ach_primary", {})
            has_vector = object_id in inputs.get("ach_vectors", {})
        else:
            known = any(d.get("demand_id") == object_id for d in inputs.get("demands", []))
            has_vector = object_id in inputs.get("demand_vectors", {})

        needs_extraction = known and (
            not has_vector or _online_refresh_needed(object_type, object_id)
        )

        if needs_extraction:
            _set_status(run_id, "running", config=_step_config(object_type, object_id, version, "disabled", "extracting", retry_of))
            with _connect() as conn:
                text, text_type = online_pipeline.extract_object(conn, object_type, object_id, version, run_id)

            _set_status(run_id, "running", config=_step_config(object_type, object_id, version, "disabled", "embedding", retry_of))
            with _connect() as conn:
                online_pipeline.embed_object(conn, object_type, object_id, text, text_type, version)

            inputs = match_loader.load_matching_inputs()

        _set_status(run_id, "running", config=_step_config(object_type, object_id, version, "disabled", "matching_b2", retry_of))
        matches = _compute_b2_matches(inputs, object_type, object_id, version)
        match_ids = [m["match_id"] for m in matches]
        with _connect() as conn:
            existing = _existing_match_ids(conn, match_ids)
        new_matches = [m for m in matches if m["match_id"] not in existing]

        # 可选的 S-16 hybrid reranker：只对本次新增候选重排，支持动态 DB 对象，失败回退 B2。
        reranker_status = "disabled"
        if reranker_enabled():
            _set_status(run_id, "running", config=_step_config(object_type, object_id, version, "pending", "reranking", retry_of))
            if inputs:
                new_matches, reranker_status = rerank_matches(new_matches, version, inputs=inputs)
            else:
                new_matches, reranker_status = rerank_matches(new_matches, version)
            logger.info(
                "S-16 reranker status for run_id=%s: %s",
                run_id,
                reranker_status,
            )

        # 先查已有 match_id，再只对新增候选做 P1，避免重复 LLM 调用。
        _set_status(run_id, "running", config=_step_config(object_type, object_id, version, reranker_status, "matching_p1", retry_of))
        p1_failed = _p1_rerank(inputs, new_matches)

        inserted = 0
        with _connect() as conn:
            for m in new_matches:
                _insert_match(conn, m)
                inserted += 1

        status = "partial" if p1_failed else "success"
        _set_status(
            run_id,
            status,
            input_count=len(matches),
            output_count=inserted,
            finished_at=_now(),
            config=_step_config(object_type, object_id, version, reranker_status, "done", retry_of),
        )
        return {
            "run_id": run_id,
            "status": status,
            "input": len(matches),
            "inserted": inserted,
            "skipped": len(existing),
        }
    except Exception:
        _set_status(run_id, "failed", finished_at=_now())
        raise


@celery_app.task(bind=True, name="backend.tasks.run_match_for_achievement")
def run_match_for_achievement(
    self,
    achievement_id: str,
    run_id: str | None = None,
    version: str = DATASET_VERSION,
    retry_of: str | None = None,
):
    """对一条成果与全量异侧需求做 B2 + P1；缺向量时自动先在线抽取+向量化。幂等写 match_score。"""
    return _run_match("achievement", achievement_id, run_id, version, retry_of)


@celery_app.task(bind=True, name="backend.tasks.run_match_for_demand")
def run_match_for_demand(
    self,
    demand_id: str,
    run_id: str | None = None,
    version: str = DATASET_VERSION,
    retry_of: str | None = None,
):
    """对一条需求与全量异侧成果做 B2 + P1；缺向量时自动先在线抽取+向量化。幂等写 match_score。"""
    return _run_match("demand", demand_id, run_id, version, retry_of)
