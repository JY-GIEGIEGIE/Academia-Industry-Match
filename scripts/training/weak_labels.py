#!/usr/bin/env python3
"""S-16 weak relevance labelling with the shared DashScope client.

The 50 frozen human pairs and the 20 query candidate lists are excluded from
the sampled training candidates. Labels are cached under ``data/interim`` and
can be resumed safely.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
for extra in (str(ROOT), str(ROOT / "scripts" / "data")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from scripts.common.llm_client import DashScopeClient, LlmClientError
from scripts.training.reranker_data import (
    DATA_DIR,
    VERSION,
    Dataset,
    load_dataset,
    pair_key,
    sample_weak_candidates,
)

PROMPT_VERSION = "s16-weak-v1"
SYSTEM_PROMPT = """你是产学研技术转化匹配的弱监督标注员。给定一条企业需求和一项技术成果，判断成果对需求的支撑程度。

严格规则：
1. 只依据给定字段判断，不得编造。
2. 只输出 JSON，不要 markdown 代码块。
3. relevance_grade 只能是 0、1、2：
   - 2 = 技术方向一致，摘要/指标/TRL 基本满足需求，可直接作为对接候选；
   - 1 = 技术方向相关、有参考价值，但关键指标、TRL、工艺、场景或成本至少一项明显不足；
   - 0 = 技术方向不相关，或只是泛泛背景，不能支撑该需求。
4. 不要因为同属电池大领域就给 1；跨领域但能解决需求关键问题的可以给 1；同领域但关键指标或 TRL 明显不满足的，按证据给 0 或 1。
5. reason 用中文，80 字以内，点出最关键的支持点或缺口。

输出 schema：
{"relevance_grade": 0, "confidence": 0.0, "reason": "..."}
"""


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _load_cache(path: Path) -> dict[str, dict[str, Any]]:
    cache: dict[str, dict[str, Any]] = {}
    if not path.exists():
        return cache
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            key = pair_key(str(row.get("demand_id")), str(row.get("achievement_id")))
            if row.get("purpose") == "train" and row.get("relevance_grade") is not None:
                cache[key] = row
    return cache


def _demand_context(demand: dict[str, Any]) -> dict[str, Any]:
    return {
        "demand_id": demand.get("demand_id"),
        "title": demand.get("title"),
        "pain_point": demand.get("pain_point"),
        "expected_solution": demand.get("expected_solution"),
        "tech_fields": demand.get("tech_fields"),
        "application_scenarios": demand.get("application_scenarios"),
        "required_trl": demand.get("required_trl"),
        "cooperation_modes": demand.get("cooperation_modes"),
        "technical_metrics": demand.get("technical_metrics"),
    }


def _achievement_context(dataset: Dataset, achievement_id: str) -> dict[str, Any]:
    achievement = dataset.achievements[achievement_id]
    label = dataset.labels[achievement_id]
    profile = dataset.profiles.get(achievement_id) or {}
    extraction = label.get("extraction") or {}
    tags = label.get("tags") or []
    tech = [
        {
            "code": tag.get("code"),
            "is_primary": tag.get("is_primary"),
            "confidence": tag.get("confidence"),
        }
        for tag in tags
        if tag.get("dimension") == "tech_field"
    ]
    scenarios = [
        tag.get("code")
        for tag in tags
        if tag.get("dimension") == "application_scenario"
    ]
    coops = [
        tag.get("code") for tag in tags if tag.get("dimension") == "cooperation_mode"
    ]
    abstract = str(achievement.get("abstract_original") or "")
    profile_text = str(profile.get("text") or "")
    return {
        "achievement_id": achievement_id,
        "title_original": achievement.get("title_original"),
        "abstract_original": abstract[:2200],
        "capability_profile_zh": profile_text[:900],
        "tech_fields": tech,
        "application_scenarios": scenarios,
        "cooperation_modes": coops,
        "trl": extraction.get("trl"),
        "trl_confidence": extraction.get("trl_confidence"),
        "key_metrics": extraction.get("key_metrics"),
        "material_system": extraction.get("material_system"),
        "ip_status": extraction.get("ip_status"),
        "publication_year": achievement.get("publication_year"),
        "type": achievement.get("type"),
    }


def _build_messages(
    dataset: Dataset, demand_id: str, achievement_id: str
) -> list[dict[str, str]]:
    demand_ctx = _demand_context(dataset.demands[demand_id])
    ach_ctx = _achievement_context(dataset, achievement_id)
    user = (
        "请评估下面需求与成果的匹配，只输出 JSON。\n\n"
        "【企业需求】\n"
        + json.dumps(demand_ctx, ensure_ascii=False, indent=1)
        + "\n\n【技术成果】\n"
        + json.dumps(ach_ctx, ensure_ascii=False, indent=1)
    )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def _validate(result: Any) -> dict[str, Any]:
    if not isinstance(result, dict):
        raise TypeError("结果不是对象")
    grade = result.get("relevance_grade")
    if isinstance(grade, bool) or not isinstance(grade, (int, float)):
        raise TypeError("relevance_grade 不是数字")
    grade = int(grade)
    if grade not in (0, 1, 2):
        raise ValueError("relevance_grade 不在 0/1/2")
    confidence = result.get("confidence", 0.0)
    try:
        confidence = float(confidence)
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = min(1.0, max(0.0, confidence))
    reason = str(result.get("reason") or "").strip()
    if not reason:
        raise ValueError("reason 为空")
    return {
        "relevance_grade": grade,
        "confidence": confidence,
        "reason": reason[:200],
    }


def label_one(
    dataset: Dataset,
    demand_id: str,
    achievement_id: str,
    slot: str,
    client: DashScopeClient,
    purpose: str = "train",
) -> dict[str, Any]:
    started = time.perf_counter()
    messages = _build_messages(dataset, demand_id, achievement_id)
    last_error = ""
    for attempt in range(3):
        try:
            result = client.chat_json(
                messages,
                temperature=0.1,
                max_tokens=300,
                timeout=45.0,
            )
            validated = _validate(result)
            return {
                "demand_id": demand_id,
                "achievement_id": achievement_id,
                "slot": slot,
                "purpose": purpose,
                "prompt_version": PROMPT_VERSION,
                "model": client.chat_model,
                "created_at": _now(),
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                **validated,
            }
        except (LlmClientError, ValueError) as exc:
            last_error = str(exc)[:300]
            if attempt < 2:
                messages = messages + [
                    {
                        "role": "user",
                        "content": (
                            "上一条输出不符合 schema："
                            f"{last_error}。请只输出合法 JSON，"
                            "relevance_grade 为 0/1/2，confidence 为 0—1。"
                        ),
                    }
                ]
    return {
        "demand_id": demand_id,
        "achievement_id": achievement_id,
        "slot": slot,
        "purpose": purpose,
        "prompt_version": PROMPT_VERSION,
        "model": client.chat_model,
        "created_at": _now(),
        "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        "relevance_grade": None,
        "confidence": 0.0,
        "reason": "",
        "error": last_error,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--per-demand", type=int, default=10)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--output", default=None)
    args = parser.parse_args()

    data_dir = Path(args.data_dir) if args.data_dir else DATA_DIR
    dataset = load_dataset(data_dir)
    cache_path = Path(
        args.output or data_dir / "interim" / f"s16_weak_labels_{VERSION}.jsonl"
    )
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache = _load_cache(cache_path)

    candidates = sample_weak_candidates(dataset, per_demand=args.per_demand)
    todo = [
        row
        for row in candidates
        if pair_key(row["demand_id"], row["achievement_id"]) not in cache
    ]
    if args.limit:
        todo = todo[: args.limit]

    print(
        f"candidates={len(candidates)} cached={len(cache)} "
        f"todo={len(todo)} output={cache_path}"
    )
    if not todo:
        _print_distribution(cache.values())
        return 0

    client = DashScopeClient()
    lock = threading.Lock()
    completed = 0
    errors = 0
    with (
        cache_path.open("a", encoding="utf-8") as out,
        ThreadPoolExecutor(max_workers=args.workers) as pool,
    ):
        futures = {
            pool.submit(
                label_one,
                dataset,
                row["demand_id"],
                row["achievement_id"],
                row["slot"],
                client,
            ): row
            for row in todo
        }
        for future in as_completed(futures):
            row = future.result()
            with lock:
                out.write(json.dumps(row, ensure_ascii=False) + "\n")
                out.flush()
                completed += 1
                if row.get("relevance_grade") is None:
                    errors += 1
                if completed % 25 == 0 or completed == len(todo):
                    print(f"  {completed}/{len(todo)} labelled, errors={errors}")
            if row.get("relevance_grade") is not None:
                cache[pair_key(row["demand_id"], row["achievement_id"])] = row

    _print_distribution(cache.values())
    return 0 if errors == 0 else 1


def _print_distribution(rows: Any) -> None:
    from collections import Counter

    grades = Counter(
        row.get("relevance_grade")
        for row in rows
        if row.get("relevance_grade") is not None
    )
    slots = Counter(
        (row.get("slot"), row.get("relevance_grade"))
        for row in rows
        if row.get("relevance_grade") is not None
    )
    print("grade distribution:", dict(sorted(grades.items())))
    print("slot x grade:", dict(sorted(slots.items(), key=lambda x: str(x[0]))))


if __name__ == "__main__":
    raise SystemExit(main())
