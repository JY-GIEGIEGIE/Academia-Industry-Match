# 后端 API 开发与运行说明

> 项目：技术转化智能匹配与产学研对接系统（课题 7，G04）
> 版本：v0.3.0
> 日期：2026-12-15
> 状态：S-19 业务 API（认证、新建/编辑、导入、检索/导出、反馈、意向、管理审核与运维）已在 BE1 功能分支实现；自动化及真实数据库/Worker 端到端联调结果待最终确认。历史真实 HTTP 冒烟测试 176 PASS / 0 FAIL / 0 SKIP（2026-11-29 基线，非 S-19 验收结果）。
> 负责人：朱柔璇（BE1）

## 1. 项目概述

本模块负责系统后端 API 的开发与集成，基于 FastAPI 提供科研成果、企业需求、标签、匹配结果、用户认证、发布流程、异步任务状态及合作意向等接口。

系统采用 PostgreSQL 存储业务数据，通过 Redis 和 Celery 执行异步匹配任务。匹配算法由 S-10 模块实现，S-11 负责 API 请求处理、数据查询、权限校验、任务投递以及结果返回，不重复实现匹配算法。

### 1.1 技术栈

| 技术 | 用途 |
|---|---|
| Python 3.11 | 项目运行基线 |
| FastAPI | 后端 HTTP API |
| Pydantic | 请求参数与响应数据验证 |
| SQLAlchemy 2 | 数据库连接及 SQL 执行 |
| PostgreSQL 16 + pgvector | 业务数据与匹配结果存储 |
| JWT / PyJWT | 身份认证及角色权限管理 |
| Redis | Celery 消息代理及结果后端 |
| Celery | 异步匹配任务执行 |
| Docker Compose | 本地服务编排 |
| pytest / pytest-cov | 自动化测试与覆盖率统计 |
| httpx | HTTP 测试客户端 |
| python-multipart | PDF 上传接口的 `multipart/form-data` 解析 |
| email-validator | 注册邮箱格式校验（Pydantic `EmailStr`） |

### 1.2 模块职责

- 实现统一 `/api/v1` 接口。
- 支持 researcher、enterprise 用户认证，并兼容 S-17 新增的 admin 角色；公开注册只允许 researcher / enterprise。
- 查询科研成果、企业需求、标签和分类信息。
- 支持已有科研成果及企业需求的发布操作。
- 发布成功后投递 Celery 匹配任务。
- 查询匹配结果及异步任务状态。
- 支持匹配任务投递失败后的安全重试。
- 支持合作意向创建、查询、确认、拒绝、关闭、未读计数及基于演示/真实账号类型的联系人披露。
- 统一业务接口的响应格式及异常处理。
- S-19 扩展注册、资料查询与修改、密码修改及管理员权限；实现自由新建成果/需求、DOI/OpenAlex 与 PDF/LLM 元数据导入、本人记录编辑、旧匹配置为 stale 与重新投递匹配任务。
- 任务状态 API 新增 `step`、`progress`、`step_message` 响应字段。Worker 实时进度写入、最新数据库内容的重新向量化及重算仍需与匹配任务负责人联调。
- S-19 新增公开检索筛选、匹配 Markdown 评估单导出、持久化反馈及管理员审核/监控接口；其中管理员重试依赖 BE2 的 `retry_of` 传递支持，部分成功任务的实质重算行为依赖 S-18。

## 2. 项目结构

以下为与 S-11 相关的主要文件：

```text
backend/
├── __init__.py
├── main.py                     # FastAPI 应用入口
├── auth.py                     # JWT 认证与角色权限
├── database.py                 # PostgreSQL 数据库连接
├── worker.py                   # Celery 应用配置
├── tasks.py                    # S-10 异步匹配任务
├── healthcheck.py              # Worker 健康检查
├── api_healthcheck.py          # API 健康检查
├── services/
│   └── match_dispatch.py       # 匹配任务投递与恢复
└── routers/
    ├── achievements.py         # 科研成果查询
    ├── demands.py              # 企业需求查询
    ├── tags.py                 # 标签查询
    ├── taxonomy.py             # 分类字典
    ├── matches.py              # 匹配结果查询
    ├── publishing.py           # 成果及需求发布
    ├── pipeline_runs.py        # 任务状态查询及投递失败重试
    ├── intents.py              # 合作意向管理
    └── admin.py                # S-19 管理审核、任务监控及 Reranker 状态
```

相关文件：

- `requirements.txt`：Python 项目依赖。
- `.env.example`：环境变量配置模板。
- `docker-compose.yml`：PostgreSQL、Redis、API、Celery Worker 与 web（Nginx 前端）服务。
- `migrations/0005_match_dispatch.sql`：匹配任务投递记录表。
- `migrations/0006_reranker_scores.sql`：S-16 双分数列与 reranker 索引。
- `migrations/0007_v1_product_features.sql`：S-17/S-19 注册、反馈等产品化数据结构扩展。
- `tests/`：自动化测试及集成冒烟测试。

## 3. 本地运行

所有命令均从项目根目录执行。

### 3.1 安装依赖

推荐使用 Python 3.11 及独立虚拟环境。

**macOS / Linux：**

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

**Windows PowerShell：**

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

若 PowerShell 禁止激活脚本，可直接执行 `.\.venv\Scripts\python.exe`，无需激活虚拟环境。

项目当前自动化测试也已在 Python 3.14.6 环境下执行通过，但正式部署应以团队统一的 Python 版本为准。

### 3.2 配置环境变量

复制配置模板：

macOS / Linux：

```bash
cp .env.example .env
```

Windows PowerShell：

```powershell
Copy-Item .env.example .env
```

检查或填写以下主要变量：

```dotenv
# PostgreSQL
DATABASE_URL=postgresql://aim:YOUR_PASSWORD@127.0.0.1:5432/s2_mvp_20261125
DEV_DB_NAME=s2_mvp_20261125

# Authentication
JWT_SECRET=YOUR_RANDOM_SECRET

# Redis / Celery（宿主机）
CELERY_BROKER_URL=redis://127.0.0.1:6379/0
CELERY_RESULT_BACKEND=redis://127.0.0.1:6379/1
```

其中 `YOUR_PASSWORD` 和 `YOUR_RANDOM_SECRET` 需要替换为本地实际配置，不应直接使用示例占位值。

使用 DashScope 模型服务时，还需根据 `.env.example` 配置 `DASHSCOPE_API_KEY` 及相关模型参数。

**注意：**

- `.env` 包含敏感信息，不应提交到 Git。
- 写库保护见 `scripts/dev/README.md` 的「写库保护口径（权威）」：黑名单、无覆盖开关。
- 开发数据库为 `s2_mvp_20261125`。
- 冻结验收数据库 `s08_v012_20261123` 不得用于开发写入或破坏性测试。
- API 与 Celery Worker 必须连接同一开发数据库。

### 3.3 启动 Docker 服务

使用项目提供的 Docker Compose 配置启动 PostgreSQL、Redis、API、Celery Worker 与 web：

```bash
docker compose up -d --build
```

检查服务状态：

```bash
docker compose ps
```

查看服务日志：

```bash
docker compose logs -f api
```

```bash
docker compose logs -f worker
```

Docker Compose 中：

- `db` 使用 PostgreSQL 16 + pgvector。
- `redis` 提供消息代理及结果存储。
- `api` 运行 FastAPI。
- `worker` 负责执行 Celery 匹配任务。
- `web` 通过 Nginx 托管前端构建产物，将 `/api` 反向代理到 `api:8000`，宿主机默认端口为 `8080`。

现有 Compose 配置通过 `DEV_DB_NAME` 指定开发数据库，通过服务名 `db` 和 `redis` 连接容器内部服务。

需要注意，首次初始化脚本只会在 PostgreSQL 数据卷首次创建时自动执行。已有数据卷不会重复运行初始化 SQL。

使用新数据库时，必须确保所需数据库表及迁移已正确应用，包括 `match_dispatch`。

### 3.4 手动启动 FastAPI

如果只使用 Docker 启动 PostgreSQL 和 Redis，也可以在宿主机运行 FastAPI：

```bash
docker compose up -d db redis
```

然后执行：

```bash
.venv/bin/python -m uvicorn backend.main:app \
  --reload \
  --host 127.0.0.1 \
  --port 8000
```

Windows PowerShell 手动启动 API：

```powershell
.\.venv\Scripts\python.exe -m uvicorn backend.main:app --reload --host 127.0.0.1 --port 8000
```

需要保证 `.env` 中的 `DATABASE_URL`、`JWT_SECRET` 等配置有效；本地实际 API 运行使用可访问的开发数据库，不可使用仅供 Mock 测试的 `s2_mvp_ci_tests` 占位地址。

如果 Docker Compose 的 `api` 服务已经占用了 8000 端口，不应再在相同端口启动第二个 FastAPI 实例。

### 3.5 访问 API 文档

启动后可以访问：

- Swagger UI：`http://127.0.0.1:8000/docs`
- OpenAPI JSON：`http://127.0.0.1:8000/openapi.json`
- 健康检查：`http://127.0.0.1:8000/health`

验证服务连接：

```bash
curl http://127.0.0.1:8000/health
```

预期成功响应：

```json
{
  "status": "ok",
  "database": "connected"
}
```

该接口确认 FastAPI 可以连接 PostgreSQL，不代表 Redis 或 Celery Worker 已完成实际任务执行。

## 4. API 接口

统一接口基础路径：

`/api/v1`

### 4.1 身份认证

| 方法 | 路径 | 功能 | 当前状态 |
|---|---|---|---|
| POST | `/auth/login` | 用户登录并获取 JWT | 既有接口 |
| GET | `/auth/me` | 查询当前认证用户 | 既有接口 |
| POST | `/auth/register` | 自助注册科研/企业账号（公开）并签发 JWT | **S-19 已实现** |
| GET | `/auth/profile` | 查询当前用户资料（JWT） | **S-19 已实现** |
| PATCH | `/auth/profile` | 修改当前用户允许编辑的资料（JWT） | **S-19 已实现** |
| POST | `/auth/password` | 修改当前用户密码（JWT） | **S-19 已实现** |

登录请求示例：

```json
{
  "username": "research_demo",
  "password": "YOUR_PASSWORD"
}
```

登录成功后，服务器返回 JWT Token 及用户信息。

需要认证的接口通过以下请求头传递 Token：

```text
Authorization: Bearer YOUR_TOKEN
```

JWT 使用 HS256 签名，有效期为 2 小时。

角色包括 `researcher`（科研人员）、`enterprise`（企业用户）和 `admin`（管理员）；**公开注册只允许前两种角色**。

S-19 注册请求包含 `username`、`password`、`role`、`display_name`、`organization`，以及可选的 `contact_email`、`contact_phone`、`industry`、`region`。至少填写一项联系方式；邮箱、联系方式长度及行业/地区枚举按 v0.3.0 冻结契约校验。注册成功后，对科研人员创建 `app_user`，对企业用户在同一事务中同时创建 `enterprise` 档案并关联 `app_user.enterprise_id`，随后签发 JWT。重复用户名或数据库唯一性冲突返回 409。

`GET /auth/profile` 返回当前用户组织、联系方式、企业关联及演示标记；`PATCH /auth/profile` 仅允许修改受控个人资料字段，不允许修改 `user_id`、`role` 或 `enterprise_id`；`POST /auth/password` 验证原密码后更新 PBKDF2-SHA256 哈希。`require_role("admin")` 支持管理员权限校验，公开注册不允许申请 `admin` 角色。

### 4.2 科研成果与企业需求

| 方法 | 路径 | 功能 | 当前状态 |
|---|---|---|---|
| GET | `/achievements` | 科研成果列表及筛选 | 既有接口 |
| GET | `/achievements/{achievement_id}` | 科研成果详情 | 既有接口 |
| GET | `/demands` | 企业需求列表及筛选 | 既有接口 |
| GET | `/demands/{demand_id}` | 企业需求详情 | 既有接口 |
| POST | `/achievements/import/doi` | DOI 导入 OpenAlex 元数据草案（researcher） | **S-19 已实现** |
| POST | `/achievements/import/pdf` | PDF 文本与 LLM 元数据草案提取（researcher） | **S-19 已实现** |
| POST | `/achievements/create` | 自由新建成果并提交匹配任务（researcher） | **S-19 已实现** |
| POST | `/demands/create` | 自由新建需求并提交匹配任务（enterprise） | **S-19 已实现** |
| PUT | `/achievements/{achievement_id}` | 本人编辑成果、置旧匹配失效并重新入队（researcher） | **S-19 API 已实现** |
| PUT | `/demands/{demand_id}` | 本人编辑需求、置旧匹配失效并重新入队（enterprise） | **S-19 API 已实现** |

列表接口支持分页：

```text
?page=1&page_size=20
```

成果列表支持技术领域、发表年份、TRL、关键词及发布状态等筛选。

需求列表支持技术领域、TRL、地区、业务状态、合作方式及发布状态等筛选。

发布状态筛选支持 `all`、`unpublished`、`published` 和 `mine`。S-19 扩展成果列表的 `cooperation_mode`、`review_status` 与 `trl_min`/`trl_max`，以及需求列表的 `keyword`、`trl_min`/`trl_max`；实际可用参数以 OpenAPI 为准。

S-19 DOI/PDF 导入接口返回**预填草案，不直接写入业务数据库、不触发匹配**。DOI 接口支持常见 DOI 格式规范化、OpenAlex 查询与摘要重建；无效 DOI 返回 422，记录不存在返回 404，上游服务错误返回 502。PDF 接口采用 `multipart/form-data` 的 `file` 字段，限制 **10 MiB（10 × 1024 × 1024 字节）**，检查 MIME、文件名、PDF 文件头及可提取文本；仅提取前 3 页，随后通过现有 DashScope 客户端生成标题、摘要及可选技术领域、TRL、技术指标建议。非 PDF 返回 415，超限返回 413，空文件/损坏/加密/可提取文本不足返回 422，上游 LLM 失败返回 502。实际调用需配置 `.env` 中的 `DASHSCOPE_API_KEY`，自动化测试使用 Mock 避免消耗 API 调用额度。

OpenAlex DOI 导入支持通过 `OPENALEX_MAILTO` 配置联系邮箱（可选）。请求包含 mailto 查询参数及 User-Agent 联系信息。对于上游 HTTP 429/503、连接超时及临时连接故障，最多尝试 3 次（首次请求及 2 次重试），重试间隔采用有限指数退避。无效 DOI 不发送上游请求；HTTP 404 及其他非临时 HTTP 错误不重试。现有 API 错误语义保持不变：无效 DOI 返回 422、记录不存在返回 404、上游请求最终失败返回 502。自动化测试通过 Mock 验证重试次数、错误处理及配置行为，不调用真实 OpenAlex API。


自由新建 `/achievements/create` 与 `/demands/create` 和原有 `POST /achievements`、`POST /demands`（存量绑定发布）为**不同入口**：新建接口验证 JWT/角色、写入业务记录和主技术标签、创建 `match_dispatch`，事务提交后投递 Celery，并返回业务 ID 与 `run_id`。可选字段都会落库：`application_scenarios` / `cooperation_modes` 先做枚举与去重校验，再以 `method='human'`、`review_status='pending'` 写入 `achievement_tag`；`trl` / `key_metrics` 写入 `achievement_extraction`，并在同一事务内先插一条 `stage='extract'` 的 provenance `pipeline_run` 满足 `extraction_run_id` 外键。

本人编辑 PUT 接口的字段白名单与 `/create` 对齐：成果可编辑 `title_original`、`abstract_original`、`primary_tech_field`、`source`、`source_id`、`doi`、`source_url`、`publication_year`、`type`、`language`、`trl`、`application_scenarios`、`cooperation_modes`、`key_metrics`；需求可编辑 `title`、`pain_point`、`expected_solution`、`required_trl`、`primary_tech_field`、`technical_metrics`、`budget_range`、`timeline`、`cooperation_modes`、`application_scenarios`、`region`、`valid_until`。

编辑时先按字段与数据库现值比对（含 `achievement_tag` / `demand_tag`、`achievement_extraction` 等外挂表）：**提交值与现值完全一致时直接返回 `200` 且 `run_id: null`，不置 `is_stale`、不创建 `match_dispatch`、不调用 Celery**；只有命中核心匹配字段（成果 `title_original`/`abstract_original`/`primary_tech_field`/`trl`/`application_scenarios`/`cooperation_modes`/`key_metrics`，需求 `title`/`pain_point`/`expected_solution`/`required_trl`/`primary_tech_field`/`technical_metrics`/`application_scenarios`/`cooperation_modes`）才在同一事务内 `UPDATE match_score SET is_stale = true` 并插入待投递任务，提交后投递 Celery；非核心字段（成果 `source`/`source_id`/`doi`/`source_url`/`publication_year`/`type`/`language`，需求 `budget_range`/`timeline`/`region`/`valid_until`）只落库不重算。

技术标签更新采用「先把旧主标签降级为 `is_primary=false`，再 `ON CONFLICT` 提升或插入新主标签」，不再删除旧标签记录；成果侧主标签写回 `review_status='pending'`（发布者不能靠编辑自审通过），需求侧沿用 `approved`。`trl` / `key_metrics` 的编辑同样先建 provenance `pipeline_run` 再 upsert `achievement_extraction`；人工写入的抽取行记为 `model='human'`，S-18 Worker 在线抽取时不覆盖人工维护的 `trl` / `trl_confidence` / `trl_evidence` / `key_metrics`（口径同 §2.2.2 的人工标签；未填过 TRL 的对象仍由 LLM 补齐，见 S-21 DEF-03）。**API 侧只保证失效标记与重新投递；Worker 读取最新 PostgreSQL 内容/embedding 并清 `is_stale` 由 S-18 的匹配任务负责。**


**S-19 Q1 契约增补（仅自由新建）：** `POST /api/v1/achievements/create`、`POST /api/v1/demands/create` 成功落库后，均返回 HTTP `200`，`data` 固定包含业务 ID、`run_id` 及 `dispatch_status`（仅 `submitted` / `retryable`）。投递成功返回 `submitted`；若数据库已提交但 Celery 投递失败且状态已记录为 `retryable`，仍返回 HTTP `200` 和原 `run_id`。前端收到 `retryable` 时提示「匹配任务待重试」，并调用 `POST /api/v1/pipeline-runs/{run_id}/retry`；重试成功返回 HTTP `202`，`dispatch_status=submitted`。只有原 `match_dispatch` 为 `retryable` 且无 `pipeline_run` 记录时才可执行该重试。

**兼容性说明：** 存量绑定发布 `POST /api/v1/achievements` 与 `POST /api/v1/demands` 仍在 Celery 投递失败时返回 HTTP `503` 及统一错误信封（`data: null`），**不**包含 `dispatch_status`。两种发布入口的失败响应有意不对称，避免改变 v0.1.2 契约。


**S-19 Q2 DOI 无摘要口径：** 若 OpenAlex 已收录有效 DOI 且返回标题与来源 ID，但未提供摘要（`abstract_inverted_index` 为空或 `null`），导入接口仍返回 HTTP `200`、`abstract_original=""` 的可编辑预填草案；前端需提示用户在调用 `/achievements/create` 前手动补齐摘要（新建接口原有最少 30 字符校验不变）。无效 DOI 仍返回 `422`、未收录返回 `404`、上游异常返回 `502`；PDF 解析缺少必要标题／摘要时的错误处理不变。

### 4.3 标签与分类

| 方法 | 路径 | 功能 |
|---|---|---|
| GET | `/taxonomy` | 获取分类字典 |
| GET | `/achievements/{achievement_id}/tags` | 获取成果标签 |
| GET | `/demands/{demand_id}/tags` | 获取需求标签 |

分类体系以项目 `data/spec/taxonomy_v0.1.md` 为依据，提供 11 个分类维度。

### 4.4 匹配结果

| 方法 | 路径 | 功能 | 当前状态 |
|---|---|---|---|
| GET | `/demands/{demand_id}/matches` | 查询需求匹配的科研成果 | 既有接口 |
| GET | `/achievements/{achievement_id}/matches` | 查询成果匹配的企业需求 | 既有接口 |
| GET | `/matches/{match_id}` | 查询完整匹配详情 | 既有接口 |
| GET | `/matches/{match_id}/export` | 导出 Markdown 格式评估单（`format=markdown`） | **S-19 已实现** |
| POST | `/matches/{match_id}/feedback` | 提交或更新匹配评价（JWT） | **S-19 已实现** |
| GET | `/matches/{match_id}/feedback` | 查询本人对该匹配的反馈（JWT） | **S-19 已实现** |
| GET | `/feedback/mine` | 分页查询本人反馈历史（JWT） | **S-19 已实现** |

列表接口支持：

- `page`：页码。
- `page_size`：每页记录数。
- `min_score`：最低匹配分数，范围 0–100。
- `is_stale`：是否查询失效匹配结果。

匹配详情包含评分、匹配原因、关联成果与需求摘要，以及风险、证据和模型版本等字段。

匹配结果由 S-10 计算并写入数据库，S-11 仅负责查询和数据返回。

> 匹配引擎（`backend/tasks.py` 的 Celery Worker）已从「读取 `data/processed/*.jsonl`」迁移为「直接从 PostgreSQL（含 pgvector）加载目标与异侧全量数据」，运行时不再依赖 `data/processed` 目录；Worker 容器无需挂载或维护该数据目录。

S-19 反馈请求包含 `rating`（`useful` / `neutral` / `irrelevant`）、不重复的枚举数组 `reason_tags` 和可选 `comment`（最多 300 字）。反馈通过 `match_feedback` 持久化：同一用户对同一匹配采用 `ON CONFLICT (match_id, user_id) DO UPDATE` 幂等更新；用户 ID 由 JWT 提取。所有已登录用户均可为存在的匹配提交反馈；不存在的 `match_id` 返回 404。`GET /matches/{match_id}/feedback` 无本人记录时返回 `data: null`；`GET /feedback/mine` 返回 `{items, pagination}`，支持 `page` / `page_size`。

匹配评估单导出接口 `GET /matches/{match_id}/export?format=markdown` 以统一响应信封返回 `filename`、`content_type`、`markdown`；缺失 Reranker 分数或 P1 证据时使用占位内容，不因此拒绝导出。不支持的导出格式返回 422。

管理员审核队列返回成果当前主技术领域（`primary_tech_field`）与技术成熟度（`trl`）；未设置时返回 `null`，供前端展示与审核表单预填。

匹配评估单导出对邮箱及可识别的电话号码进行脱敏，同时保留普通数值指标。仅靠文本格式无法保证识别所有电话号码，敏感联系方式不应包含在公开匹配证据中。

## 5. 发布与异步匹配

### 5.1 发布接口

| 方法 | 路径 | 权限 |
|---|---|---|
| POST | `/achievements` | researcher |
| POST | `/demands` | enterprise |

科研成果发布请求示例：

```json
{
  "achievement_id": "EXISTING_ACHIEVEMENT_ID",
  "updates": {}
}
```

企业需求发布请求示例：

```json
{
  "demand_id": "EXISTING_DEMAND_ID",
  "updates": {}
}
```

**本节仅描述兼容 v0.1.2 的存量绑定发布接口**：只支持发布数据库中已有且尚未发布的记录，`updates` 必须为空对象。S-19 的自由新建与本人编辑分别使用 §4.2 的 `/achievements/create`、`/demands/create` 和对应 PUT 路由，均在 API 侧实现数据库事务和匹配任务投递。

发布成功后：

1. 检查 JWT 身份与角色权限。
2. 检查业务记录是否存在且尚未发布。
3. 在同一数据库事务内更新发布状态并创建 `match_dispatch` 投递记录。
4. 提交数据库事务。
5. 向 Celery 投递对应的 S-10 匹配任务。
6. 返回 `run_id`，用于后续任务状态查询。

### 5.2 任务状态查询

```text
GET /api/v1/pipeline-runs/{run_id}
```

该接口需要有效 JWT Token。

支持的状态：

| 状态 | 含义 |
|---|---|
| `running` | 任务正在执行 |
| `success` | 任务成功完成 |
| `partial` | 任务部分完成 |
| `failed` | 任务执行失败 |

响应包含：

- `run_id`
- `stage`
- `status`
- `started_at`
- `finished_at`
- `step`：当前处理步骤（可为 `null`）
- `progress`：0–100 的进度值（可为 `null`）
- `step_message`：当前步骤说明（可为 `null`）

这三个新增字段从 `pipeline_run.config` JSONB 中读取，非法进度值安全置为 `null`。**历史任务或尚未初始化进度的任务三项均返回 `null`**；仅当任务已写入进度元数据且 `status='success'` 时，归一为 `step="done"`、`progress=100`。标准 `step` 枚举为 `queued(5) → extracting(25) → embedding(45) → matching_b2(65) → reranking(80) → matching_p1(92) → done(100)`，由 Worker 写入 `config`。

状态查询读取数据库中的 `pipeline_run` 记录。任务刚提交但 Worker 尚未创建该记录时，查询可能暂时返回 404。

### 5.3 任务投递失败重试

```text
POST /api/v1/pipeline-runs/{run_id}/retry
```

该接口用于恢复匹配任务**投递失败**，并非任意重跑已执行的匹配任务。

重试需要满足：

- 用户已认证。
- 操作者为原始发布者，且角色正确。
- 业务记录的发布归属仍然有效。
- 匹配任务尚未进入 `pipeline_run`。
- `match_dispatch` 状态为 `retryable`，或为超过超时阈值的 `submitting`。

符合条件的任务将复用原始 `run_id` 进行重新投递，成功接收时返回 HTTP 202。

系统通过持久化 `match_dispatch` 记录维护任务投递状态，降低消息代理暂时不可用时任务丢失的风险。

### 5.4 可选 S-16 hybrid reranker（双分数）

S-16 弱监督 reranker 作为 **worker 侧可选能力**接入，默认关闭；默认 B2/P1 行为不变。采用 **双分数落库**：`total_score` 始终是 B2/P1 分数，`reranker_score` 是可选重排分数，API 用 `ranking` 读时选择。

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `RERANKER_ENABLED` | `false` | 设为 `true` 时启用 |
| `RERANKER_MODEL_PATH` | `data/interim/s16_final_model.joblib`（Compose 内为 `/app/data/interim/s16_final_model.joblib`） | 10-seed hybrid 模型（可切为 `s16_v2_model.joblib`） |
| `RERANKER_VERSION` | 空（自动识别） | 可选显式覆盖版本标识；Worker 推理运行时优先读取 joblib bundle 内置 `version` 字段，而轻量级只读状态探针 `reranker_info()`（供 `GET /api/v1/admin/reranker/status` 调用）为避免在 API 进程反序列化约 19 MB 模型文件，仅按 `RERANKER_VERSION` → 文件名词干是否含 `v2`（如 `s16_v2_model.joblib` → `s16-hybrid-v2`，否则 `s16-hybrid-v1`）解析。若自定义模型文件名不含 `v2`，请同时显式设置 `RERANKER_VERSION=s16-hybrid-v2` |
| `AIM_DATA_DIR` | 仓库 `data/`；Compose `api`/`worker` 为 `/app/data` | v0.1.2 processed/eval 与可选评估摘要目录（只读挂载） |

启用流程：

1. 应用迁移：`migrations/0006_reranker_scores.sql`（新增 `reranker_score` / `reranker_model` / `reranker_version`）。
2. 生成模型：`data/interim/s16_final_model.joblib`（见下）。
3. 回填已有行（只写 reranker 三列，不改 `total_score`）：

```bash
python scripts/training/backfill_reranker_scores.py \
  --match-id match_dem_005_ach_openalex_W4200428349
```

行为：

1. worker 对本次新增 B2 候选计算 reranker 分数，写入同一 `match_score` 行；P1 仍按 B2 分数选择 Top-K，并写 `risk`/`evidence`/`reason`。
2. `total_score` / `model` / `prompt_version` 保持 B2/P1 口径；`reranker_score` / `reranker_model` / `reranker_version` 单独记录。
3. API 列表/详情支持 `ranking=default|reranker`：
   - `default`：按 `total_score` 排序，`ranking_score=total_score`。
   - `reranker`：按 `reranker_score` 排序，列表只返回 `reranker_score` 非空记录，`min_score` 作用于 reranker 分数；详情缺失返回 409。
4. 模型、依赖或 v0.1.2 特征缺失时回退 B2，匹配任务不失败；`pipeline_run.config.reranker` 记录 `disabled` / `s16-hybrid` / `fallback` / `unsupported-version`。

模型文件不入库，需先在本地生成：

```bash
export AIM_DATA_DIR=<repo>/data
python scripts/training/final_reranker.py \
  --labels data/interim/s16_weak_1392.jsonl \
  --weights 0.65,0.15,0.20 --seeds 10
# 输出 data/interim/s16_final_model.joblib
```

启用示例：

```bash
RERANKER_ENABLED=true docker compose up -d --build worker
```

真实 HTTP 冒烟（需 API 已应用 0006 且目标行已回填）：

```bash
python tests/smoke_test_s16_reranker.py   --match-id match_dem_005_ach_openalex_W4200428349
```

S-16 离线指标：50 对 AUC 0.9364 vs B2 0.8904；360 候选对 AUC 0.9010 vs 0.8620（95% CI 0.0081–0.0711）；18 query nDCG 0.8465 vs 0.8076。50 对样本较小，单独不显著；详见 `docs/09-项目管理/训练实验_弱监督reranker_2026-11-29.md`。

## 6. 合作意向管理

| 方法 | 路径 | 功能 |
|---|---|---|
| POST | `/intents` | 创建合作意向 |
| GET | `/intents` | 查询合作意向列表 |
| POST | `/intents/{intent_id}/confirm` | 确认合作意向 |
| POST | `/intents/{intent_id}/decline` | 拒绝合作意向 |
| POST | `/intents/{intent_id}/close` | 关闭尚处于 `expressed` 状态的合作意向 |
| GET | `/intents/unread-count` | 查询当前用户收到且待确认的意向数量 |
| GET | `/intents/{intent_id}/contact` | 确认后按账号类型获取真实或模拟联系人 |


所有合作意向接口均需要 JWT 认证，并根据业务双方的参与关系执行权限检查。

### 6.1 创建合作意向

请求示例：

```json
{
  "achievement_id": "ach_openalex_W4200428349",
  "demand_id": "dem_005",
  "note": "希望进一步了解合作可行性"
}
```

其中 `note` 为可选附言，最多 300 字。

创建合作意向要求成果与需求均已发布，并且操作者为相关业务记录的参与方。

系统防止同一成果和需求组合重复创建合作意向。

### 6.2 确认与拒绝

新建合作意向处于 `expressed` 状态。

符合权限要求的接收方可以执行：

- `confirm`：将状态改为 `confirmed`。
- `decline`：将状态改为 `declined`。

只有处于 `expressed` 状态的合作意向允许确认或拒绝，已经完成状态变更的合作意向不能重复确认。

`POST /intents/{intent_id}/close` 仅允许对 `expressed` 意向执行关闭操作，成功后状态为 `closed`，记录 `closed_at` 并撤销联系方式披露。`GET /intents/unread-count` 返回 `{ "pending_confirm_count": N }`，只统计当前用户收到、尚未处理的意向，不含本人发起的意向。

### 6.3 联系方式披露（真实账号与演示账号）

只有已确认合作且已开放联系方式的业务双方可以查询联系人。演示账号返回模拟联系人信息，真实账号返回注册资料中的联系人姓名、所属机构、邮箱和电话；两个参与方分别根据各自的 `is_demo` 标记决定是否模拟。

返回数据包含：

```json
{
  "researcher_contact": {
    "name": "科研方演示联系人",
    "email": "researcher@example.invalid",
    "phone": "000-0000-0001"
  },
  "enterprise_contact": {
    "name": "企业方演示联系人",
    "email": "enterprise@example.invalid",
    "phone": "000-0000-0002"
  },
  "is_simulated": true
}
```

以上为联系人数据字段示例。实际接口响应还包含 `code`、`message`、`data` 及合作状态等字段。

以上是两端均为演示账号的响应示例，联系人均为模拟数据，不代表真实个人联系方式。真实账号返回实际保存的联系方式；响应顶层 `is_simulated` 仅在双方均为演示账号时为 `true`。

### 6.4 管理审核与运维监控（S-19）

管理员路由统一要求 `role=admin`；未认证返回 `40101`，非管理员返回 `40301`。以下路径均以 `/api/v1` 为前缀：

| 方法 | 路径 | 功能 |
|---|---|---|
| GET | `/admin/overview` | 成果、需求、匹配、意向、反馈及近 24 小时任务统计 |
| GET | `/admin/review-queue` | 审核队列与状态筛选、分页 |
| POST | `/admin/achievements/{achievement_id}/review` | 审核成果及可选修正主技术方向、TRL；记录审核人/时间 |
| GET | `/admin/pipeline-runs` | 按状态分页查询任务与脱敏后的投递错误摘要 |
| POST | `/admin/pipeline-runs/{run_id}/retry` | 对 `failed` / `partial` 任务创建新的 run ID 并重投，返回 HTTP 202 |
| GET | `/admin/reranker/status` | 查询 Reranker 开关、模型标识/版本和离线评测摘要 |

管理员重试**不同于** §5.3 的发布者投递失败重试：它针对已执行且状态为 `failed` / `partial` 的任务，必须创建新的 `run_id`，并由 Worker 在新任务 `pipeline_run.config.retry_of` 中记录原任务 ID；原任务记录保持不变。该能力需与 BE2 `retry_of` 接口及 S-18 的 `partial` 重算逻辑联调。

Reranker 状态接口不会暴露模型的服务器绝对路径。Compose 的 `api` 服务现已以只读方式挂载 `./data:/app/data:ro` 并透传 `AIM_DATA_DIR` / `RERANKER_*` 环境变量：当 `data/interim/s16_final_metrics.json` 或 `s16_v2_metrics.json` 存在时，接口分别返回 `offline_evaluation` 与 `feedback_retraining` 脱敏摘要；文件缺失时对应字段返回 `null`，不影响核心业务功能。

S-22 反馈重训结果摘要包含 `baseline_version`、`candidate_version`、`base_weak_rows`、`feedback_rows_used`、`intent_rows_used`（对应 `audit.intent_pairs_used`，即未与显式反馈重叠、独立并入训练集的去重正向意向对数）、`excluded_eval_overlaps` 及 `v1`/`v2` 在 50 对 AUC、360 候选对 AUC 与 18 条 query nDCG@10 上的对比值与差值。

## 7. 响应格式与错误处理

业务接口通常采用统一响应格式：

```json
{
  "code": 0,
  "message": "success",
  "data": {}
}
```

常见错误码：

| HTTP 状态 | 业务错误码 | 说明 |
|---|---|---|
| 400 | 40001 | 请求错误 |
| 401 | 40101 | 未认证或 Token 无效 |
| 403 | 40301 | 无访问权限 |
| 404 | 40401 | 业务记录不存在 |
| 405 | 40501 | 请求方法不允许 |
| 409 | 40901 | 资源状态冲突 |
| 422 | 42201 | 参数验证失败 |
| 500 | 50001 | 内部服务错误 |
| 503 | 50301 | 服务暂时不可用，例如匹配任务投递失败 |

业务异常示例：

```json
{
  "code": 40901,
  "message": "Record already published",
  "data": null
}
```

未注册的 API 路由同样使用统一错误响应格式。FastAPI/Starlette 的 HTTP 异常由 `starlette.exceptions.HTTPException` 处理器统一转换为 `code`、`message`、`data` 结构；对已有路由使用不支持的 HTTP 方法时返回 HTTP 405 与业务码 `40501`。

例如，请求不存在的接口 `GET /api/v1/nonexistent-endpoint` 时，返回 HTTP 404：

```json
{
  "code": 40401,
  "message": "Not Found",
  "data": null
}
```

该处理器同时兼容业务代码通过 FastAPI `HTTPException` 抛出的异常，保留原有 HTTP 状态码及响应头。

详细字段、参数及响应结构以项目 API 接口契约及 Swagger/OpenAPI 为准。

## 8. 测试与验证

### 8.1 自动化测试

自动化 pytest 用例通过 `tests/conftest.py` 提供仅供 Mock 测试的 `DATABASE_URL` 和 `JWT_SECRET` 默认占位值；不需要创建名为 `s2_mvp_ci_tests` 的数据库。API 运行、真实 HTTP 冒烟和数据库集成测试则必须使用实际可访问的开发数据库。Mock 用例不验证数据库表结构、SQL 执行或迁移是否已应用。

S-19 自动化用例覆盖注册、企业档案关联、个人资料、密码修改、管理员权限、成果/需求创建、DOI/PDF 导入异常与字段清洗、PUT 编辑、旧匹配失效与任务投递、任务进度响应字段、公开检索与导出、反馈及合作意向扩展、管理员审核与运维接口，以及静态 `/create`、`/import` 路由优先级。主要使用 Mock 数据库与 Celery，不访问真实 OpenAlex、DashScope、PostgreSQL 或 Redis。

可单独运行以下用例：

```bash
.venv/bin/python -m pytest tests/test_auth_api.py tests/test_api_skeleton.py \\
  tests/test_publishing_edit.py tests/test_pipeline_runs_progress.py \\
  tests/test_api_contract.py tests/test_match_dispatch.py -v
```

新增 S-19 接口可按 `python -m pytest -q tests/test_match_feedback_post.py tests/test_match_feedback_get.py tests/test_match_feedback_mine.py tests/test_admin_review_queue.py tests/test_admin_achievement_review.py tests/test_admin_overview.py tests/test_admin_pipeline_runs.py tests/test_admin_pipeline_retry.py tests/test_admin_reranker_status.py` 运行专项单测；完整回归仍需执行 `python -m pytest -q`。

**最新测试执行状态以本分支实际 pytest 输出为准；下方 2026-11-29 的通过数和覆盖率为历史基线，不代表 S-19 新增端点已通过真实数据库集成验收。**

在项目根目录执行（macOS / Linux）：

```bash
.venv/bin/python -m pytest tests/ -v
```

Windows PowerShell 执行全部 pytest：

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests
```

检查后端覆盖率（macOS / Linux）：

```bash
.venv/bin/python -m pytest tests/ \
  --cov=backend \
  --cov-branch \
  --cov-report=term-missing
```

Windows PowerShell 覆盖率命令：

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests --cov=backend --cov-branch --cov-report=term-missing
```

以下为 **2026-11-29 在 PR #39 最新代码提交 `defb268` 上重跑的结果**：

| 指标 | 结果 |
|---|---:|
| 自动化测试 | 305 passed |
| 失败 | 0 |
| 后端总体覆盖率 | 80% |
| Publishing API 覆盖率 | 98% |
| Match dispatch 覆盖率 | 95% |
| Pipeline status/retry 覆盖率 | 94% |

上述自动化测试包含其他工作流的既有测试，S-11 新增测试主要验证 API 契约、认证、成果与需求查询、发布事务、匹配查询、合作意向及任务投递和恢复逻辑。

部分测试使用 MagicMock 模拟数据库或异步任务依赖，不等同于完整真实环境端到端测试。

**测试范围说明：**

本 PR 新增的 API 自动化测试主要使用 FastAPI TestClient、MagicMock 和依赖覆盖，验证接口逻辑、权限控制、响应结构及异常处理。

这些测试不会连接真实 PostgreSQL 数据库，因此不能验证实际 SQL 执行、数据库 schema、迁移应用情况或数据库连接稳定性。

真实 HTTP 冒烟测试单独执行，用于验证开发环境中现有业务数据的接口读取结果，不等同于完整数据库集成验收。真实 SQL/schema 集成测试可在后续独立测试环境中补充。

### 8.2 真实 API 集成冒烟测试

启动 FastAPI 和真实开发数据库服务后执行。脚本只通过 `__main__` 运行真实 HTTP 请求，`pytest` 不应将 `run_*` 函数当成 Mock API 单测收集。

运行前需要有效的 `DATABASE_URL`、`JWT_SECRET`，以及演示账号 `research_demo` / `enterprise_demo` 的密码。脚本默认交互式询问密码；也可事先设置 `SMOKE_RESEARCHER_PASSWORD` 和 `SMOKE_ENTERPRISE_PASSWORD`（请勿提交凭据到 Git）。

macOS / Linux：

```bash
.venv/bin/python tests/smoke_test_s11.py
```

如需检查已有任务状态：

```bash
.venv/bin/python tests/smoke_test_s11.py \
  --run-id run_09555ebb6d154cc9837fdbd2e069212c
```

示例中的 `run_09555...` 是 2026-11-28 冒烟记录中的任务 ID；数据库重置或切换开发库后可能不存在，运行前请替换为当前库中实际存在的 `run_id`。

Windows PowerShell：

```powershell
.\.venv\Scripts\python.exe tests\smoke_test_s11.py --run-id run_09555ebb6d154cc9837fdbd2e069212c
```

脚本默认使用 `http://127.0.0.1:8000`，需要连接其他主机时可通过 `--base` 指定。Windows 若要使用环境变量提供演示密码，可在当前 PowerShell 会话设置 `$env:SMOKE_RESEARCHER_PASSWORD` 与 `$env:SMOKE_ENTERPRISE_PASSWORD`，不要把密码写入仓库文件。

该脚本使用 S-13 演示账号及数据：

- 科研账号：`research_demo`
- 企业账号：`enterprise_demo`
- 科研成果：`ach_openalex_W4200428349`
- 企业需求：`dem_005`

脚本通过 `httpx` 发送真实 HTTP 请求，验证认证、业务数据、匹配关系、合作意向及已有匹配任务状态。

最近一次完整真实 HTTP 验证结果（2026-11-28 至 11-29，Gate 1/Gate 2 证据采集；代码基线 `main b42fd04`）：

| 指标 | 结果 |
|---|---:|
| 冒烟测试检查数 | 176 |
| 通过 | 176 |
| 失败 | 0 |
| 跳过 | 0 |

完整输出见 `docs/09-项目管理/证据/gate2/smoke_test_s11.txt`，证据索引见 `docs/09-项目管理/证据/gate2/README.md`。早期 S-11 只读冒烟 37 项的历史记录见 `docs/09-项目管理/S-11_后端API集成冒烟测试报告_2026-11-28.md`。

## 9. 常见问题

### 9.1 `DATABASE_URL is not set`

检查 `.env` 是否存在，确认 `DATABASE_URL` 已正确配置。

### 9.2 写入被拒绝：`database is protected from writes`

目标库被写保护黑名单拒绝。检查 `.env` 中的 `DATABASE_URL`，换到名单外的库；该拒绝没有覆盖开关。完整口径见 `scripts/dev/README.md` 的「写库保护口径（权威）」。

名单外的库名不再限制前缀，因此压测库、CI 库可以直接使用，无需改代码。

### 9.3 `JWT_SECRET is not configured`

检查 `.env` 中是否配置 `JWT_SECRET`。修改后重新启动 FastAPI。

### 9.4 API 返回 HTTP 401 或 403

检查是否提供有效 Bearer Token，以及当前用户角色是否拥有对应操作权限。

### 9.5 发布接口返回 HTTP 409

业务记录可能已发布。当前 MVP 不允许重复发布同一记录。

### 9.6 Celery 投递失败，返回 HTTP 503

检查 Redis 和 Celery Worker：

```bash
docker compose ps
docker compose logs --tail=100 redis
docker compose logs --tail=100 worker
```

检查 `match_dispatch` 的投递状态。若任务满足恢复条件，可由原发布者调用 retry 接口。

不要直接对已执行任务重复投递。

### 9.7 匹配任务状态查询返回 HTTP 404

确认 `run_id` 正确，并检查该任务是否已经在数据库中生成 `pipeline_run` 记录。

`match_dispatch` 记录存在不一定表示 Worker 已经开始执行。

### 9.8 Swagger 页面无法访问

确认 FastAPI 正在运行，检查 `8000` 端口是否被其他服务占用：

```bash
docker compose ps
```

如果已经启动 Compose 的 `api` 服务，无需再启动另一个使用相同端口的 Uvicorn 进程。

## 10. 当前测试范围与限制

当前 S-11 核心 API 已实现，Mock 自动化测试通过；最新真实只读 HTTP 冒烟测试 **176 项通过、0 项失败、0 项跳过**，覆盖认证、成果/需求/标签查询、双向匹配、合作意向与联系方式、已有 Celery 任务状态。Gate 1/Gate 2 证据另行覆盖真实发布 → Celery 匹配 → 双端推荐 → 意向确认的完整链路，以及 API/worker/web 重启后的状态持久化。

尚未覆盖或尚待验证：

- S-19 新建/编辑接口在真实 PostgreSQL 中的事务、约束、标签关联与完整 HTTP 集成验证（目前侧重 Mock 单测）。
- 旧匹配 `is_stale=true` 后，Worker 使用最新数据库内容与 embedding 完成实际重算、清除失效标记。
- `step`、`progress`、`step_message` 的 Worker 侧实时写入与持续更新（API 侧读取逻辑已实现）。
- Redis 实际断连后的故障注入与恢复流程。
- 并发任务投递及重复执行保护。
- 更大数据量下的性能与稳定性。
- S-19 管理员派生重试需在 PR #58 的 `retry_of` 参数接入后进行真实 Worker 联调；`partial` 重跑可能因既有非 stale 匹配被跳过，需 S-18 修正或确认。
- S-22 反馈重训评估尚无确定的输出格式，管理员 Reranker 状态接口暂返回 `feedback_retraining: null`。

其中部分业务逻辑已有单元或模拟 API 测试覆盖。真实故障注入及并发场景可在后续系统集成验收中补充。

## 11. 相关文档

- `data/spec/data_contract_v0.1.md`：数据契约。
- `data/spec/taxonomy_v0.1.md`：技术分类体系。
- `docs/02-需求分析/数据API契约_v0.1.2.md`：存量接口与数据结构规范。
- `docs/02-需求分析/数据API契约增量_v0.3.0_冻结版_2026-12-09.md`：S-19 新增接口、字段校验、权限及错误码的冻结规范（以仓库内实际文件路径为准）。
- `docs/09-项目管理/S-11_后端API集成冒烟测试报告_2026-11-28.md`：早期只读真实 API 集成测试记录。
- `docs/09-项目管理/证据/gate2/README.md`：Gate 1/Gate 2 证据索引（176 项冒烟、双端一致性、持久化与隐私检查）。
- `.env.example`：本地环境配置模板。
- `docker-compose.yml`：服务部署及运行配置。

## 12. 版本记录

| 版本 | 变更内容                                                                                                                                                                | 负责人 |
|---|---------------------------------------------------------------------------------------------------------------------------------------------------------------------|---|
| v0.1.2（2026-11-28） | 补充 S-11 后端 API 运行与测试说明、跨平台命令；更新 Stage 3 真实 HTTP 冒烟结果为 37 PASS / 0 FAIL / 0 SKIP；确认 S-13 主匹配对双端查询与已有任务状态核查通过，保留 Mock 测试范围说明。                                         | 朱柔璇（BE1） |
| v0.1.2（2026-11-29） | 修复：将 HTTP 异常处理器注册到 `starlette.exceptions.HTTPException`，统一未知 API 路由的 HTTP 404 响应格式为 `code=40401`、`message="Not Found"`、`data=null`；补充 HTTP 405 业务码 `40501`；同步更新 API 契约测试与文档，保持现有业务异常处理行为不变。 | 朱柔璇（BE1） |
| v0.3.0（2026-12-10） | 在原 S-11 文档对应章节补充 S-19 六条产品 API 骨架、权限与错误处理；明确既有存量绑定接口保持兼容，以及业务实现尚未完成。 | 朱柔璇（BE1） |
| v0.3.0（2026-12-12） | 更新 S-19 认证、个人资料、密码修改、自由新建、DOI/PDF 导入、本人编辑、匹配重新投递及任务进度查询的实现说明；补充测试命令与 Worker/真实数据库联调限制，不改写历史冒烟和覆盖率数据。 | S-19 后端开发 |
| v0.3.0（2026-12-12，评审修订） | 同步评审后的口径：编辑字段白名单与 `/create` 对齐、无实际变化不置 stale 不重算、`cooperation_modes` 归入核心匹配字段、主标签改降级+提升、新建可选字段落库、进度仅对已初始化任务归一为 `done`。 | 贾越（PM） |
| v0.3.0（2026-12-15） | 仅补充检索、导出、反馈、合作意向扩展、管理员六项 API 的实际实现及测试入口；记录 PR #58、S-18 和 S-22 联调依赖，不改动原有运行说明或历史测试数据。 | 朱柔璇（BE1） |
