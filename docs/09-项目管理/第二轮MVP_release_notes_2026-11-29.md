# v0.2.0-mvp 第二轮 MVP 发布说明

> 发布日期：2026-11-29
> 类型：第二轮冲刺 / 发布—匹配—意向闭环 MVP
> 数据基线：`v0.1.2`
> 代码基线：`main` `b42fd04` + 本 S-15 文档/证据提交
> 拟发布 tag：`v0.2.0-mvp`（在本文件与 S-16 PR #41 合并审批完成后创建）
> 状态：**主链可演示；Gate 1 功能通过；Gate 2 主链质量项通过；S-16 合并与 tag 待审批。**

## 1. 版本范围

本轮交付一个可演示的双向匹配业务闭环：

- 科研用户 `research_demo` 登录，发布一项已入库成果。
- 企业用户 `enterprise_demo` 登录，发布一条已入库需求。
- 发布动作写入开发库 `s2_mvp_20261125`，并创建 `pipeline_run` / Celery 匹配任务。
- 匹配引擎生成 B2 结果，并对 Top-K 做 P1 LLM 精排，写入理由、四项风险与原文证据。
- 科研端和企业端从各自入口看到同一 pair、同一 `match_id`、同一分数。
- 意向表达、双方确认、mock 联系方式披露。
- Nginx + Docker Compose 提供 `db`、`redis`、`api`、`worker`、`web` 五服务。

不在本轮范围：注册、完整 RBAC、管理后台、真实联系人披露、合同/支付/IM、完整反向评测集。

## 2. 验收结果

### Gate 1

- 成果 `ach_openalex_W4200428349` 由 `research_demo` 真实发布：`run_97af0a9f8e174c61a05fd852ee3b6f73`，success，13/13。
- 需求 `dem_005` 由 `enterprise_demo` 真实发布：canonical `run_bdadf6ff79424fc2bf7812fe2e3eb2d9`，partial，48/48。
- 主 pair：`match_dem_005_ach_openalex_W4200428349`，69.17，`qwen3.8-flash` / `v0.1`，risk/evidence 非空。
- 意向：`intent_0faff009447b4181ac832e3d10799b4f`，`confirmed`，`contact_revealed=true`。
- 双端页面、API、DB 和重启后持久化均通过。

### Gate 2

- P1 反向一致性：18/18。
- 证据可追溯：54/54 原文片段逐字匹配；四项风险结构 18/18 完整。
- P1 理由 LLM 反判：18/18 supported。
- B2 降级语义：41 条 B2 行 `risk/evidence` 全为 null，0 条伪造。
- 隐私：11 个作者名、5 个机构名 0 泄露；企业化名；4 条联系人视图均为 mock。
- 测试：后端 305 passed + 4 subtests；前端 42 passed；lint/build 通过；真实 smoke 176/176；开发库检查 ALL CHECKS PASSED。
- Compose：五服务 healthy；API/worker/web 重启后状态保留。

完整记录：`docs/09-项目管理/第二轮验收记录_2026-11-25.md`。

## 3. 已知限制 / 待办

1. **Gate 1 前快照缺失**：未保留 Gate 1 前 `pg_dump` 与 unbound 检查输出；最终状态已核验，但不能按快照回滚。
2. **需求真实发布两次**：`run_e2f6...` 与 canonical `run_bdad...`；最终同一 pair 只有一条 `match_score`，严格“只发布一次”口径未满足。
3. **页面证据为最终态只读复核**：意向创建/确认未在 11/29 页面复核中重放；证据覆盖 confirmed 与 mock 披露，但不含“点击表达”的动作截图。
4. **S-16 报告待合并**：报告在 PR #41，指标完整；合并需要 PM/用户批准。当前 main 尚未包含该报告与可选 reranker。
5. **P1 样本为 18 条**：不是原计划的 20 条；18 条均来自真实开发库并可反查。
6. **50 对人工 pair 非严格盲测**：S-16 报告已如实披露；q19/q20 未覆盖。
7. **Vite 构建有 chunk >500kB 提示**：不影响运行；后续可做代码分割。
8. **release tag 未创建**：需在 S-15 文档与 S-16 PR 合并后创建 `v0.2.0-mvp`。

## 4. 运行方式

```bash
# 仓库根目录
cp .env.example .env   # 填入本地配置；不要把 .env 提交
docker compose up -d --build
docker compose ps
```

- Web/Nginx：`http://127.0.0.1:8080`
- API：`http://127.0.0.1:8080/api/v1`
- 开发库：`s2_mvp_20261125`（只写开发库；验收库 `s08_v012_20261123` 只读）
- 演示账号：`research_demo` / `enterprise_demo`（密码见本地种子配置，不写入仓库）

## 5. 证据索引

- Gate 1 页面证据：`docs/09-项目管理/证据/gate1_ui/`
- Gate 2 检查证据：`docs/09-项目管理/证据/gate2/`
- 验收记录：`docs/09-项目管理/第二轮验收记录_2026-11-25.md`
- 演示脚本：`docs/09-项目管理/第二轮演示脚本_2026-11-25.md`
- S-16 报告（PR #41）：`docs/09-项目管理/训练实验_弱监督reranker_2026-11-29.md`

## 6. 数据与安全

- 不提交 `.env`、API Key、密码、完整 `data/raw` / `data/interim` / `data/processed` 数据或模型权重。
- 本地发布后快照仅保存在 `E:/SEM-软工管/_s15_evidence/`，不进入仓库。
- mock 联系方式只使用 `example.invalid` 与 `000-...`，不代表真实联系人。
- `v0.1.2` 数据未被修改；本轮只写开发库。
