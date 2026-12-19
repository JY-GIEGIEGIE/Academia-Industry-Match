# S-16 弱监督 reranker 训练脚本

> 数据基线：`v0.1.2`；数据目录默认仓库根目录的 `data/`，可用 `AIM_DATA_DIR` 覆盖。
> 训练依赖见 `scripts/training/requirements.txt`，不加入主 `requirements.txt`，避免影响 API/CI 环境。

## 文件

| 文件 | 作用 |
|---|---|
| `reranker_data.py` | 加载 v0.1.2 数据、构造 demand-achievement 特征、采样弱标签候选 |
| `weak_labels.py` | 调 DashScope `qwen3.8-flash` 生成 0/1/2 弱标签，缓存到 `data/interim/` |
| `llm_eval.py` | 对 50 对人工 pair 和 20 条 query 候选跑同一 LLM grader，作为基线 |
| `select_labels.py` | 按文件顺序选取确定性弱标签子集（最终模型用 1392 条） |
| `reranker_eval.py` | pair AUC/accuracy 与 query nDCG@10 评估函数，供训练、消融和最终模型脚本复用 |
| `train_reranker.py` | 单模型训练、GroupKFold CV、B2/reranker/LLM 对比 |
| `experiment_variants.py` | binary / regression / LambdaRank / B2 融合的消融实验 |
| `final_reranker.py` | 最终 hybrid（binary 0.65 + regression 0.15 + B2 0.20），10-seed 集成 |
| `retrain_with_feedback.py` | S-22 反馈驱动增量重训（显式反馈 + 隐式正向意向融合弱标签，严守冻结评测隔离，支持 DB 与 JSONL 快照双模式） |
| `backfill_reranker_scores.py` | 回填已有 `match_score` 行的 reranker 三列（不改 `total_score`，自动写入 bundle 版本标识） |

## 复现命令

```bash
cd <repo>
export AIM_DATA_DIR=<repo>/data
pip install -r scripts/training/requirements.txt

# 1) 弱标签（可断点续跑；约 10 分钟，需 DASHSCOPE_API_KEY）
python scripts/training/weak_labels.py --per-demand 16 --workers 10

# 2) 选取最终训练子集（1392 条）
python scripts/training/select_labels.py --limit 1392

# 3) LLM 基线（50 对 + 18 条可映射 query 的候选，约 3 分钟）
python scripts/training/llm_eval.py --workers 12

# 4) 最终模型与指标
python scripts/training/final_reranker.py \
  --labels data/interim/s16_weak_1392.jsonl \
  --weights 0.65,0.15,0.20 --seeds 10
```

输出（均在 `data/interim/`，不入库）：

- `s16_weak_labels_v0.1.2.jsonl`：弱标签缓存
- `s16_weak_1392.jsonl`：最终训练子集
- `s16_eval_labels_v0.1.2.jsonl`：LLM 评估缓存
- `s16_final_metrics.json`：最终指标
- `s16_final_model.joblib`：10-seed hybrid 模型（仅本地）
- `s16_final_feature_importance.csv`、`s16_query_detail.csv`、`s16_pair_errors.csv`

## 数据库双分数回填与冒烟

```bash
# 1) 应用迁移（由 load_db.py --migrate 自动执行，或手动 psql -f）
psql "$DATABASE_URL" -f migrations/0006_reranker_scores.sql

# 2) 回填已有 match_score（只写 reranker 三列，不改 total_score）
python scripts/training/backfill_reranker_scores.py --dry-run
python scripts/training/backfill_reranker_scores.py \
  --match-id match_dem_005_ach_openalex_W4200428349

# 3) 真实 HTTP 冒烟（需 API 已加载新路由）
python tests/smoke_test_s16_reranker.py \
  --match-id match_dem_005_ach_openalex_W4200428349
```

API 读取：`ranking=default` 按 `total_score`；`ranking=reranker` 按 `reranker_score`，列表过滤空值，详情缺失返回 409。

## 口径

- 50 对人工 pair 只做冻结测试；训练只用 LLM 弱标签。
- 20 条 query 的 18 条可映射候选（360 对）作为辅助 ranking 评估；`q19`/`q20` 没有单一 demand 锚点，不参与 demand-anchored nDCG。
- 最终权重在 360 候选对 AUC 与 query nDCG 上选择；50 对在开发过程中用于诊断，不是严格盲测，报告已注明。
- 不修改 `data/processed/` 与 `data/eval/` 的冻结文件。

## S-22 反馈驱动增量重训

```bash
# 1) 离线快照模式（直接复现 s16-v2 与 v1/B2 对比）
python scripts/training/retrain_with_feedback.py \
  --feedback-file data/manifests/feedback_annotations_s22_v0.1.2.jsonl

# 2) 将同一反馈快照幂等写入可写开发库（受 READONLY_PROTECTED_DBS 保护）
python scripts/training/retrain_with_feedback.py \
  --feedback-file data/manifests/feedback_annotations_s22_v0.1.2.jsonl \
  --dsn "$DATABASE_URL" --seed-db

# 3) 直接从 PostgreSQL 的 match_feedback + intent 表读取重训
python scripts/training/retrain_with_feedback.py --dsn "$DATABASE_URL"

# 4) 回填 s16-v2 分数（自动写入 reranker_version=s16-hybrid-v2）
python scripts/training/backfill_reranker_scores.py \
  --model-path data/interim/s16_v2_model.joblib --overwrite
```

输出：
- `data/interim/s16_v2_model.joblib`、`data/interim/s16_v2_metrics.json`（本地，不入库）
- `data/manifests/training_s22_v0.1.2.json`（可入库清单，记录样本审计与对比指标）
- `GET /api/v1/admin/reranker/status` 自动读取 `s16_v2_metrics.json` 返回脱敏 `feedback_retraining` 摘要。
