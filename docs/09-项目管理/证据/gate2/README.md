# Gate 1 / Gate 2 证据说明

> 采集时间：2026-11-28 至 2026-11-29（UTC+8）
> 代码基线：`main` `b42fd04`
> 数据基线：`v0.1.2`；开发库 `s2_mvp_20261125`
> 主演示对：`ach_openalex_W4200428349` + `dem_005`

## 文件

| 文件 | 内容 | 结果 |
| --- | --- | --- |
| `../gate1_ui/gate1_ui_evidence.json` | 两个独立浏览器上下文分别登录科研/企业账号，打开推荐、详情、意向页；记录页面文本、截图路径、控制台/页面/请求错误 | 9 项 summary 全 true |
| `../gate1_ui/*.png` | 六张 1440×1000 全页截图（双端推荐/详情/意向） | 已采集 |
| `reverse_consistency.json` | 18 条 P1 的需求侧/成果侧列表与详情查询 | 18/18 通过 |
| `evidence_traceability.json` | 54 条 `snippets` 的 `source_ref` 与原文逐字校验、风险结构、B2 null 语义、stale/partial 统计 | 54/54；B2 0 条伪造；stale 0 |
| `p1_reason_rejudge.json` | `qwen3.8-flash` 对 18 条 P1 理由做证据一致性反判 | 18/18 supported |
| `privacy.json` | 作者/机构泄露检查、企业化名、mock 联系方式 | 0 泄露；4 条联系人视图全 mock |
| `persistence_restart.json` | 重启 API/worker/web 后的 DB/API 状态 | 全部保留 |
| `gate1_state_snapshot.json` | 主 pair、意向、pipeline_run、match_dispatch、计数 | 见文件 |
| `smoke_test_s11.txt` | `tests/smoke_test_s11.py` 真实 HTTP 冒烟 | 176 passed |
| `check_dev_db.txt` | `check_dev_db.py --require-binding --require-dispatch` | ALL CHECKS PASSED |
| `backend_pytest.txt` | main `b42fd04` 后端全量 pytest | 305 passed + 4 subtests |
| `frontend_test.txt` | main `b42fd04` 前端单元测试 | 42 passed |
| `frontend_lint.txt` | `eslint .` | 通过 |
| `frontend_build.txt` | `vue-tsc --noEmit && vite build` | 通过（chunk 提示） |
| `compose_ps.txt` | 五个 Compose 容器状态 | 全部 healthy |

## 复现命令

### 页面级证据（只读）

需要 Node.js、`playwright-core` 与系统 Chrome；脚本不提交仓库，运行方式与 `scripts` 中现有开发工具一致：

```bash
node run_gate1_ui.js
```

脚本用两个独立 `browser.newContext()` 分别登录 `research_demo` / `enterprise_demo`，监听 `console`、`pageerror`、`requestfailed`，最后写入 `gate1_ui_evidence.json`。

### 反向一致性与可追溯

使用开发库与本地 API：

```bash
# 读取全部 P1 行（model=qwen3.8-flash），两侧列表 + 详情比对
# 读取 match_score.evidence 的 snippets 并逐字比对 source_ref
# 读取 match_score.risk 验证四项风险
```

对应 Python 检查在 PM 本地临时脚本中执行，结果已固定为 JSON；关键口径见验收记录 §2.2–§2.3。

### 真实 HTTP smoke

```bash
SMOKE_RESEARCHER_PASSWORD=<demo password> \
SMOKE_ENTERPRISE_PASSWORD=<demo password> \
python tests/smoke_test_s11.py \
  --base http://127.0.0.1:8080 \
  --run-id run_97af0a9f8e174c61a05fd852ee3b6f73 \
  --run-id run_bdadf6ff79424fc2bf7812fe2e3eb2d9
```

### 开发库检查

```bash
python scripts/dev/check_dev_db.py \
  --dsn 'postgresql://aim:***@127.0.0.1:5432/s2_mvp_20261125' \
  --require-binding --require-dispatch \
  --expect-achievement-id ach_openalex_W4200428349 \
  --expect-demand-id dem_005
```

## 解释与边界

- 页面证据采集于 API/worker/web 重启之后，证明状态持久化；不是发布动作的实时录屏。
- 主 pair 的意向在 Gate 1 已 `confirmed`；为避免破坏留用状态，11/29 复核没有再次创建/确认意向。截图不含“点击表达”的动作帧，详见验收记录 §0.1。
- P1 反判使用 `qwen3.8-flash`，只作为证据一致性检查，不作为人工真值。
- `reverse_consistency.json` 的 18 条是开发库当前全部 P1 行；不是原计划的 20 条，未凑数。
- `gate1_state_snapshot.json` 不含完整数据；完整开发库快照在本地 `E:/SEM-软工管/_s15_evidence/`，不入库。
