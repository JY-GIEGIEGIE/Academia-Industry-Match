#!/usr/bin/env python3
"""回归验证：DB 模式 vs JSONL 模式的 B2 分数误差 < 1e-4。

验证 `backend/services/match_loader.py`（从 PostgreSQL/pgvector 加载）与
`b2_matcher` 的文件加载是否产出相同的 B2 分数。两侧都用同一个纯函数
`b2_matcher.match_demand` / `b2_matcher.cosine`，唯一差异是加载的向量：
  - JSONL 侧：`data/processed/*.jsonl` 里的 float64 向量
  - DB 侧：pgvector `vector(1024)`（float4 存储）

因此误差来源只应是 float32 存储精度（~1e-6 级余弦、~1e-4 级 0—100 分数），
用 < 1e-4 作为「读错对象/维度/归一化」等真 bug 的门槛。

覆盖样本：s08 存量演示对（主 + 备选）+ `data/eval/pair_labels_v0.1.2.jsonl` 的 50 对。

用法（需 DATABASE_URL 指向已导入 v0.1.2 的开发库，且 data/processed/ 有原 JSONL）：
    python verify_db_vs_jsonl.py
退出码：0 = PASS；1 = FAIL。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

# 本文件位于 tests/ 下，仓库根是 parents[1]，不是 parent。
_ROOT = Path(__file__).resolve().parents[1]
_DATA_SCRIPT_DIR = _ROOT / "scripts" / "data"
for _p in (str(_ROOT), str(_DATA_SCRIPT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from config import EVAL_DIR, PROCESSED_DIR  # noqa: E402
from scripts.match import b2_matcher  # noqa: E402
from backend.services import match_loader  # noqa: E402

VERSION = "v0.1.2"
TOLERANCE = 1e-4

# s08 存量演示对（主演示 + 备选），见 docs/09-项目管理/第二轮演示数据与发布口径_2026-11-25.md
DEMO_PAIRS: list[tuple[str, str]] = [
    ("dem_005", "ach_openalex_W4200428349"),
    ("dem_005", "ach_openalex_W4403341708"),
]


def _eval_pairs() -> list[tuple[str, str]]:
    pairs_path = EVAL_DIR / f"pair_labels_{VERSION}.jsonl"
    pairs: list[tuple[str, str]] = []
    with pairs_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            if rec.get("demand_id") and rec.get("achievement_id"):
                pairs.append((rec["demand_id"], rec["achievement_id"]))
    return pairs


def _load_jsonl_inputs() -> dict:
    labels_path = PROCESSED_DIR / f"achievements_labeled_{VERSION}.jsonl"
    embeddings_path = PROCESSED_DIR / f"embeddings_{VERSION}.jsonl"
    demands_path = PROCESSED_DIR / f"demands_{VERSION}.jsonl"

    demands: list[dict] = []
    with demands_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                demands.append(json.loads(line))

    return {
        "ach_primary": b2_matcher.load_achievement_primary(labels_path),
        "ach_trl": b2_matcher.load_achievement_trl(labels_path),
        "ach_vectors": b2_matcher.load_vectors(embeddings_path, "achievement", "capability_profile"),
        "demand_vectors": b2_matcher.load_vectors(embeddings_path, "demand", "need_profile"),
        "demands": demands,
    }


def _raw_b2_score(inputs: dict, demand_id: str, achievement_id: str) -> tuple[float | None, str | None]:
    """复现 match_demand 的硬过滤 + 余弦，返回 (原始 0—100 分数, 状态)。

    状态 None 表示正常有分；否则为跳过原因（demand_missing / demand_vector_missing /
    ach_primary_missing / ach_vector_missing / hard_filtered）。返回原始 cosine*100
    （未 normalize_cosine 的 round），以便做 < 1e-4 的敏感比较。
    """
    demand = next((d for d in inputs["demands"] if d.get("demand_id") == demand_id), None)
    if demand is None:
        return None, "demand_missing"
    dvec = inputs["demand_vectors"].get(demand_id)
    if dvec is None:
        return None, "demand_vector_missing"
    primary = inputs["ach_primary"].get(achievement_id)
    if not primary:
        return None, "ach_primary_missing"
    avec = inputs["ach_vectors"].get(achievement_id)
    if avec is None:
        return None, "ach_vector_missing"
    if primary["code"] not in set(demand.get("tech_fields") or []):
        return None, "hard_filtered"
    return b2_matcher.cosine(dvec, avec) * 100.0, None


def main() -> int:
    jsonl = _load_jsonl_inputs()
    db = match_loader.load_matching_inputs()

    pairs = list(dict.fromkeys(DEMO_PAIRS + _eval_pairs()))

    max_err = 0.0
    failures = 0
    compared = 0
    for demand_id, achievement_id in pairs:
        j_score, j_status = _raw_b2_score(jsonl, demand_id, achievement_id)
        d_score, d_status = _raw_b2_score(db, demand_id, achievement_id)

        # 两侧「跳过原因」不一致才是真 bug（读错 tech_fields / 缺向量等）；同缺不算。
        if j_status or d_status:
            if j_status != d_status:
                failures += 1
                print(f"[状态不一致] {demand_id} x {achievement_id}: jsonl={j_status} db={d_status}")
            continue

        err = abs(j_score - d_score)
        max_err = max(max_err, err)
        compared += 1
        if err >= TOLERANCE:
            failures += 1
            print(
                f"[超差] {demand_id} x {achievement_id}: "
                f"jsonl={j_score:.8f} db={d_score:.8f} err={err:.2e}"
            )

    print(f"覆盖 pair={len(pairs)}  可比对={compared}  max_err={max_err:.2e}  failures={failures}")

    if failures:
        print("FAIL：存在状态不一致或 B2 分数误差 >= 1e-4")
        return 1
    print(f"PASS：DB 与 JSONL 的 B2 分数最大误差 {max_err:.2e} < {TOLERANCE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
