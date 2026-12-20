# 数据与 API 契约增量规范 v0.3.0（第三轮结项冲刺·冻结版）

> 项目：技术转化智能匹配与产学研对接系统（课题 7，G04）
> 版本：`v0.3.0`（M1 冻结版，100% 向后兼容 `数据API契约_v0.1.2.md`）
> 日期：2026-12-09（基于 2026-12-07 初稿及组内评审意见定稿）
> 状态：**已冻结（M1 契约冻结生效）**
> 主责冻结：朱柔璇（BE1）、张小桐（BE2）、贾越（PM）

---

## 1. 兼容与演进原则

1. **向后兼容 `v0.1.2`**：`v0.1.2` 全部既有路径、响应信封 `{code, message, data}`、`snake_case` 命名、ISO 8601 时间格式、分页结构 `{items, pagination}` 以及现有 17 张表存量记录保持兼容，确保既有 Gate 1/2 自动化测试（305 后端单测与 176 smoke）平滑过渡或仅做增量适配。
2. **明确分离“存量绑定”与“自由新建/编辑”**：保留 `POST /api/v1/achievements`、`POST /api/v1/demands` 对存量绑定载荷（`{achievement_id, updates:{}}`）的兼容；新增显式新建入口 `/create`、导入入口 `/import/doi` 与 `/import/pdf`，以及本人已发布记录编辑入口 `PUT /{id}`。
3. **不越权覆写冻结评测集**：任何在线新建、编辑或反馈重训严禁修改 `eval_query`、`eval_label` 及 `v0.1.2` 原始文件；只读验收库 `s08_v012_20261123` 通过 `READONLY_PROTECTED_DBS` 严格禁止写入。
4. **增量文档的解释顺序与冻结效力**：本文件为第三轮冲刺 M1 正式冻结契约，与 `数据API契约_v0.1.2.md` 共同构成开发与联调的唯一准绳；本文件仅补充或明确变更的能力，未变更的既有接口字段、状态码、角色权限及 `v0.1.2` 数据约定仍以原契约为准。
5. **路由注册顺序约束（强制）**：`/achievements/create`、`/achievements/import/doi`、`/achievements/import/pdf`、`/demands/create` 与 `/intents/unread-count` 等固定路径**必须**优先于 `/{achievement_id}`、`/{demand_id}`、`/{intent_id}` 等动态路径注册，避免被动态路由错误捕获。

---

## 2. 数据库增量 DDL 规范（`migrations/0007_v1_product_features.sql`）

以下变更必须保持**幂等可重跑**（`IF NOT EXISTS` / 先 `DROP CONSTRAINT IF EXISTS` 再 `ADD CONSTRAINT`），对齐真实迁移文件 `0001–0006` 约束：

### 2.1 `app_user` 表扩展（用户注册、RBAC 与真实自填联系方式）

| 列名 | 类型与约束 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `role`（更新约束） | `TEXT NOT NULL CHECK (role IN ('researcher', 'enterprise', 'admin'))` | — | 新增 `admin` 管理员角色 |
| `organization` | `TEXT NOT NULL DEFAULT ''` | `''` | 所属高校/科研院所或企业名称 |
| `enterprise_id` | `TEXT NULL REFERENCES enterprise(enterprise_id) ON DELETE SET NULL` | `NULL` | `role='enterprise'` 新注册用户自动关联企业档案，满足 `demand.enterprise_id NOT NULL` |
| `contact_email` | `TEXT NULL` | `NULL` | 新注册用户自填联系邮箱；种子演示号保持 `NULL` |
| `contact_phone` | `TEXT NULL` | `NULL` | 新注册用户自填联系电话；种子演示号保持 `NULL` |
| `is_demo` | `BOOLEAN NOT NULL DEFAULT false` | `false` | `research_demo` / `enterprise_demo` / `admin_demo` 置 `true` |

**企业注册落库兜底（应用层写入口径）**：保留 `enterprise` 原有 `NOT NULL` 约束，注册表单未提供的字段按 `industry='other'`、`region='other'`、`size='small'`、`main_business=organization` 补齐；同时置 `is_simulated=false`、`source_note='user_registered'`。`enterprise` 创建与 `app_user` 插入及绑定必须在同一数据库事务内完成，避免留下孤立记录。`app_user.is_demo` 是判断演示账号的唯一依据，严禁按用户名判断。

> 依据：`docs/09-项目管理/0007_字段说明_2026-12-07.md`「企业注册的必填兜底」。此处描述应用层写入默认值，不代表放宽或修改 `enterprise` 原表列的数据库约束。

### 2.2 `achievement` 与 `demand` 约束扩展、非空补齐与联调硬约束

1. **`achievement.source` 枚举扩展**：
   - 更新 `CHECK (source IN ('openalex', 'arxiv', 'cnipa', 'user_manual', 'user_pdf'))`，允许用户手动或上传 PDF 新建成果落库。
2. **`achievement.publication_year` 区间扩展**：
   - 将允许区间从 `2000–2026` 扩至 `1900–2100`（`CHECK (publication_year BETWEEN 1900 AND 2100)`）。
3. **`achievement` 审核审计列**：
   - 新增 `reviewed_by TEXT NULL REFERENCES app_user(user_id) ON DELETE SET NULL`、`reviewed_at TIMESTAMPTZ NULL`、`review_note TEXT NULL`。
4. **外键写入顺序强制约束**：
   - `achievement_extraction.extraction_run_id` 引用 `pipeline_run(run_id)`（`NOT NULL REFERENCES pipeline_run(run_id) ON DELETE RESTRICT`），因此 Worker 落库抽取结果前**必须**在同一事务或前置步骤先 `UPSERT` 对应的 `pipeline_run(run_id)` 记录。
   - 上述规则属于入库阶段写序约定，DOI/PDF 预填草案阶段不写入数据库。

#### 2.2.1 自由新建记录的 `NOT NULL` 字段全量补齐规范（对齐 `0001_init.sql`）

`0007` 不放宽既有 `achievement` / `demand` 表的 `NOT NULL` 约束。`POST /api/v1/achievements/create` 与 `POST /api/v1/demands/create` 写库时，必须按以下冻结规则补齐全部 `NOT NULL` 字段：

| 对象 | 字段 | 约束与类型 | 冻结写入规则 | 依据或注意事项 |
| --- | --- | --- | --- | --- |
| `achievement` | `source_id` | `TEXT NOT NULL` | DOI/OpenAlex 导入优先保留真实来源 ID（如 `W...`）；手工/PDF 新建生成唯一 `manual_<uuid12>` / `pdf_<uuid12>` | 满足 `UNIQUE (source, source_id)` 唯一约束 |
| `achievement` | `language` | `TEXT NOT NULL` (`en\|zh\|mixed\|unknown`) | DOI 导入取 OpenAlex 返回值；手工/PDF 未显式传入时，由后端按标题+摘要的中英文字符占比自动判断 `zh` / `en` / `mixed`，无法识别时兜底 `unknown` | 补齐 `0001_init.sql` 必填列，避免 `INSERT` 报 500 |
| `achievement` | `type` | `TEXT NOT NULL` (`article\|review\|preprint\|patent\|other`) | 请求未传时默认写 `'other'`；DOI/PDF 预填草案默认预填 `'article'` | 补齐 `0001_init.sql` 必填列，避免 `INSERT` 报 500 |
| `achievement` | `publication_year` | `INTEGER NOT NULL` (`1900..2100`) | **未填写时写当前年份（2026，即写入当年年份）**；前端不增加额外“缺省年份”徽标或 UI 状态 | 避免平添前端 UI 状态 |
| `achievement` | `source_url` | `TEXT NOT NULL` | 未提供时写空字符串 `''` | 满足 `NOT NULL`；禁止伪造外部 URL；可选 `doi` 若为空串需归一化为 `NULL` 以免触发 `ux_achievement_doi` 冲突 |
| `achievement` | `retrieved_at` | `TIMESTAMPTZ NOT NULL` | 写入时取 `now()` | 记录系统接收时间戳 |
| `achievement` | `content_hash` | `TEXT NOT NULL` | 对归一化的 `title_original\|abstract_original\|doi\|source_id` 计算 SHA-256 | 保持既有成果去重口径 |
| `achievement` | `clean_status` | `TEXT NOT NULL` | 固定写 `'published'` | 新建成果发布即进入可匹配/可浏览态 |
| `achievement` | `review_status` | `TEXT NOT NULL` | 固定写 `'pending'` | 等待管理员审核，大厅仍可见（见 §3.4） |
| `achievement` | `dataset_version` | `TEXT NOT NULL` | 固定写 `'v0.1.2'` | 与 reranker 及读取器版本筛选口径一致 |
| `demand` | `enterprise_id` | `TEXT NOT NULL` | 使用当前企业用户的 `app_user.enterprise_id`；老演示企业账号缺失时兼容绑定 `'ent_006'` | 满足 `REFERENCES enterprise(enterprise_id)` |
| `demand` | `region` | `TEXT NOT NULL` | 未提供时写 `'other'` | 保留既有地域枚举约束 |
| `demand` | `status` | `TEXT NOT NULL` (`draft\|active\|expired\|closed`) | `/demands/create` 固定写 `'active'` | 补齐 `0001_init.sql` 必填列，避免 `INSERT` 报 500 |
| `demand` | `valid_until` | `DATE NOT NULL` | **未填写时后端默认写 `今天 + 90 天`**；前端表单提示“默认有效期 90 天，可自定义” | 满足 `DATE NOT NULL` 与有效期语义 |
| `demand` | `is_simulated` | `BOOLEAN NOT NULL` | 固定写 `false` | 与新账号真实发布语义一致 |
| `demand` | `source_note` | `TEXT NOT NULL` | `/demands/create` 固定写 `'user_created'` | 补齐 `0001_init.sql` 必填列，避免 `INSERT` 报 500 |
| `demand` | `content_hash` | `TEXT NOT NULL` | 对归一化的 `title\|pain_point\|expected_solution` 计算 SHA-256 | 沿用现有需求数据构建口径 |
| `demand` | `dataset_version` | `TEXT NOT NULL` | 固定写 `'v0.1.2'` | 避免新数据因版本不匹配跳过 reranker |

#### 2.2.2 新建记录的初始主标签写库时机与 Worker 分工（强制）

- **API 事务内同步写主标签**：
  - `POST /api/v1/achievements/create` 要求必填 `primary_tech_field`，后端必须在同一个创建事务内同步向 `achievement_tag` 写入该主标签（`dimension='tech_field'`、`code=primary_tech_field`、`is_primary=true`、`confidence=1.0`、`method='human'`、`review_status='pending'`），确保提交后立即能被列表页 `GET /api/v1/achievements?tech_field=...` 筛出。
  - `POST /api/v1/demands/create` 要求必填 `primary_tech_field`，后端必须在同一个创建事务内同步写入 `demand.tech_fields = [primary_tech_field]`（供 `GET /api/v1/demands?tech_field=...` 筛选）并向 `demand_tag` 写入主标签（`dimension='tech_field'`、`code=primary_tech_field`、`is_primary=true`、`confidence=1.0`、`method='human'`、`review_status='approved'`）。
- **Worker 在线抽取分工边界**：
  - 后续 Celery Worker 在线抽取仅补充次标签（`tech_field` 下 `is_primary=false`）、`application_scenario`、`cooperation_mode`、TRL / 关键指标 / `achievement_extraction`、中文能力画像（`achievement_text`）及 1024 维 `embedding`。
  - Worker **严禁**覆盖用户在创建/编辑时显式指定的主方向标签（`method='human'` 且 `is_primary=true`），并必须遵守 `ux_achievement_tag_primary` 唯一部分索引约束；仅允许原发布者通过 `PUT` 编辑或管理员通过 `/api/v1/admin/achievements/{id}/review` 修改主标签（修改时需先将旧主标签置为 `is_primary=false` 再写入/提升新主标签）。

#### 2.2.3 编辑重算（`PUT`）与 `match_feedback` 历史保留联动规范（强制）

- 保持 `match_feedback.match_id REFERENCES match_score(match_id) ON DELETE CASCADE` 外键约束与现有 `match_id` 生成规则（`match_{demand_id}_{achievement_id}`）不变，无需新增历史映射表。
- **`PUT` 绝不 `DELETE` 旧 `match_score` 行**：编辑接口仅在事务内执行 `UPDATE match_score SET is_stale = true WHERE achievement_id = :id`（或 `demand_id = :id`）。
- **Worker 编辑重算必须走 `UPSERT`**：改造现有 `backend/tasks.py`（原实现会跳过已存在 `match_id` 且 SQL 使用 `ON CONFLICT (match_id) DO NOTHING`）。当执行重算任务时，Worker 不得跳过处于 `is_stale = true` 的已有 `match_id`，写库 SQL 改为：
  `INSERT INTO match_score (...) VALUES (...) ON CONFLICT (match_id) DO UPDATE SET total_score = EXCLUDED.total_score, tag_score = EXCLUDED.tag_score, semantic_score = EXCLUDED.semantic_score, llm_score = EXCLUDED.llm_score, reason = EXCLUDED.reason, risk = EXCLUDED.risk, evidence = EXCLUDED.evidence, model = EXCLUDED.model, prompt_version = EXCLUDED.prompt_version, reranker_score = EXCLUDED.reranker_score, reranker_model = EXCLUDED.reranker_model, reranker_version = EXCLUDED.reranker_version, is_stale = false, created_at = EXCLUDED.created_at`。
- 对于重算后不再命中硬过滤的旧匹配对，保留其 `is_stale = true` 状态而不做物理删除。该策略同时保证新分数即时生效且永不触发 `match_feedback.match_id ON DELETE CASCADE`，用户历史反馈天然保留。

### 2.3 `intent` 表扩展（附言与主动关闭）

| 列名 | 类型与约束 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `note` | `TEXT NULL` | `NULL` | 发起意向时附带的合作诉求说明（≤300 字） |
| `closed_at` | `TIMESTAMPTZ NULL` | `NULL` | 主动撤回或关闭意向时间戳（启用原有枚举值 `closed`） |

### 2.4 新增表 `match_feedback`（匹配反馈采集）

```sql
CREATE TABLE IF NOT EXISTS match_feedback (
    feedback_id   TEXT PRIMARY KEY,
    match_id      TEXT NOT NULL REFERENCES match_score(match_id) ON DELETE CASCADE,
    user_id       TEXT NOT NULL REFERENCES app_user(user_id) ON DELETE CASCADE,
    rating        TEXT NOT NULL CHECK (rating IN ('useful', 'neutral', 'irrelevant')),
    reason_tags   JSONB NOT NULL DEFAULT '[]'::jsonb,
    comment       TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_match_feedback_user UNIQUE (match_id, user_id)
);
CREATE INDEX IF NOT EXISTS ix_match_feedback_match ON match_feedback (match_id);
CREATE INDEX IF NOT EXISTS ix_match_feedback_rating ON match_feedback (rating, updated_at DESC);
```

> `reason_tags` 标准枚举：`["field_mismatch", "trl_gap", "metric_shortfall", "coop_conflict", "evidence_weak"]`。

**幂等更新规范**：`feedback_id` 采用 `fb_<uuid12>`；同一 `(match_id, user_id)` 依托数据库唯一约束执行 `INSERT ... ON CONFLICT (match_id, user_id) DO UPDATE` 覆盖 `rating`、`reason_tags`、`comment` 与 `updated_at`，避免并发竞态。`reason_tags` 后端校验为上述枚举组成的无重复数组（非法枚举返回 `42201`）。

---

## 3. 新增与变更 RESTful API 规范

### 3.1 认证、注册与个人资料

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| `POST` | `/api/v1/auth/register` | 公开 | 自助注册科研或企业账号 |
| `GET` | `/api/v1/auth/profile` | JWT | 获取当前用户完整资料与联系方式 |
| `PATCH` | `/api/v1/auth/profile` | JWT | 部分更新显示名、所属机构与自填联系方式 |
| `POST` | `/api/v1/auth/password` | JWT | 校验原密码后修改密码 |

- **`POST /api/v1/auth/register` 请求与约束**：
  - 请求体：`{ "username": "string(3..32)", "password": "string(6..64)", "role": "researcher|enterprise", "display_name": "string", "organization": "string", "contact_email": "string|null", "contact_phone": "string|null", "industry": "optional enum", "region": "optional enum" }`。
  - **字段校验规则**：统一执行首尾去空格；`display_name` 与 `organization` 不允许为空白串；`contact_email` 与 `contact_phone` **至少填写一项**（均为空或 `null` 时返回 `42201`），空串 `""` 归一化存为 `NULL`；非空 `contact_email` 校验邮箱格式，非空 `contact_phone` 做宽松字符串长度校验（如 `6..32` 字符，不假定单一地区号码格式）；`industry` / `region` 仅接受既有 taxonomy / DB 枚举值（非法值返回 `42201`）。
  - **角色约束**：公开注册仅允许 `researcher` 和 `enterprise`，**严禁自助注册 `admin`**（传入 `admin` 返回 `42201`）；`username` 冲突返回 `40901`。
  - 当 `role === "enterprise"` 时，后端在同一事务内自动创建一条 `enterprise` 记录（`display_name = organization`、`industry = 请求值 or 'other'`、`region = 请求值 or 'other'`、`size = 'small'`、`main_business = organization`、`is_simulated = false`、`source_note = 'user_registered'`）并绑定至 `app_user.enterprise_id`。
  - 响应 `data` 与登录一致：`{ "token": "...", "user": { user_id, username, role, display_name, organization, is_demo } }`。

- **`GET /api/v1/auth/profile` 规范**：
  - 仅允许读取当前认证用户本人资料，返回 `data`：`{ "user_id": "...", "username": "...", "role": "...", "display_name": "...", "organization": "...", "enterprise_id": "...|null", "contact_email": "...|null", "contact_phone": "...|null", "is_demo": false }`。

- **`PATCH /api/v1/auth/profile` 规范**：
  - 允许**部分更新** `display_name`、`organization`、`contact_email`、`contact_phone`；未传入的字段保持原值不变。
  - `contact_email` 或 `contact_phone` 传入 `null` 或空串 `""` 时，表示**清空该单项联系方式**（写为 `NULL`）；但更新生效后两项**不得同时为空**，若清空后 `contact_email` 与 `contact_phone` 均为 `NULL` 则拒绝提交并返回 `42201`。
  - `username`、`role`、`user_id`、`is_demo`、`enterprise_id` 不得通过此接口修改（服务端忽略或校验拒绝）。成功响应返回更新后的完整 `profile` 对象（同 `GET /auth/profile`）。

- **`POST /api/v1/auth/password` 规范**：
  - 请求体：`{ "current_password": "...", "new_password": "string(6..64)" }`。
  - 校验旧密码正确性（错误返回 `40001`，且提示文案不泄露多余账户信息）、新密码长度（`6..64`）以及新旧密码不得相同（`42201`）。密码仍沿用现有 PBKDF2-SHA256 格式存储，不返回明文及哈希。
  - **JWT 失效策略（已冻结）**：本系统不引入 Redis Token 黑名单，修改密码成功后**不强制失效**已签发的旧 JWT（旧 Token 按既有 2 小时有效期自然过期）；前端在收到改密成功响应后，主动清除本地 `sessionStorage` 中的 Token 并跳转至登录页重新登录。

---

### 3.2 多模态成果导入、自由新建与编辑重算

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| `POST` | `/api/v1/achievements/import/doi` | `researcher` | 凭 DOI 拉取 OpenAlex 元数据返回预填草案（不直接入库） |
| `POST` | `/api/v1/achievements/import/pdf` | `researcher` | 上传论文 PDF 提取文本并经 LLM 生成预填草案（不直接入库） |
| `POST` | `/api/v1/achievements/create` | `researcher` | 自由新建科研成果并触发在线抽取 + 匹配流水线 |
| `PUT` | `/api/v1/achievements/{achievement_id}` | 原发布者 | 部分更新本人已发布成果；核心字段变更时标旧匹配 `is_stale=true` 并重算 |
| `POST` | `/api/v1/demands/create` | `enterprise` | 自由新建企业技术需求并触发在线抽取 + 匹配流水线 |
| `PUT` | `/api/v1/demands/{demand_id}` | 原发布者 | 部分更新本人已发布需求；核心字段变更时标旧匹配 `is_stale=true` 并重算 |

1. **`POST /api/v1/achievements/import/doi`**：
   - 请求体：`{ "doi": "10.1021/acsenergylett.1c02428" }`（兼容 `https://doi.org/` / `http://dx.doi.org/` / `doi:` 前缀自动归一化）。
   - 错误口径：DOI 输入格式不合法返回 `42201`；合法 DOI 在 OpenAlex 未收录或未找到返回 `40401`；OpenAlex 上游超时或响应异常返回 `50201`。

   - **S-19 Q2 增补（DOI 无摘要）：** 合法 DOI 已被 OpenAlex 收录、且有来源 ID 和标题，但无可用摘要时，`POST /api/v1/achievements/import/doi` 返回 HTTP `200` 预填草案，`abstract_original` 固定为 `""`。用户应在调用 `/achievements/create` 前手动补充摘要；`/create` 的摘要长度校验不变。DOI 格式错误 `42201`、未收录 `40401`、上游异常 `50201` 口径不变；PDF 缺少必要标题／摘要不适用此放宽。
   - 返回 `data`：`{ "source": "openalex", "source_id": "W...", "doi": "...", "source_url": "...", "title_original": "...", "abstract_original": "...", "publication_year": 2022, "type": "article", "language": "en" }`。**严格剥离作者与机构字段**；若上游缺少 `type`，预填草案默认给 `"article"`；若上游失败，前端保留手动录入入口。

2. **`POST /api/v1/achievements/import/pdf`**：
   - 请求：`multipart/form-data`，字段 `file`；后端同时校验文件名扩展名（`.pdf`）与 MIME（`application/pdf`），大小限制 `≤ 10 MB`（超限返回 `41301`，非 PDF 返回 `41501`）。
   - 处理：使用 `pymupdf` 仅提取前 3 页纯文本；空文件、损坏文件、加密文件、扫描版或有效字符 `< 100` 返回 `42201`（附可读提示引导改用 DOI 或手动录入，严禁向前端暴露异常堆栈）；经 `qwen3.8-flash` 抽取预填草案（上游 LLM 超时或异常返回 `50201`）。
   - 返回 `data`：`{ "source": "user_pdf", "type": "article", "title_original", "abstract_original", "suggested_tech_field", "suggested_trl", "suggested_metrics", "raw_excerpt" }`。该响应仅为预填草案，不写入数据库。

3. **`POST /api/v1/achievements/create` 请求体**：
   - 必填：`title_original`、`abstract_original`（≥30 字）、`primary_tech_field`（来自 taxonomy）；
   - 可选：`source`（默认 `user_manual`，或由预填带入 `openalex`/`user_pdf`）、`source_id`、`doi`、`source_url`、`publication_year`（缺省写入当年年份 `2026`）、`type`（缺省写入 `'other'`）、`language`（缺省自动判定 `zh`/`en`/`mixed`/`unknown`）、`trl`（`1..9` 或 `null`）、`application_scenarios`（数组）、`cooperation_modes`（数组）、`key_metrics`（数组）。
   - 行为：生成 `ach_user_<uuid12>`，按 §2.2.1 补齐全部 `NOT NULL` 字段，置 `publisher_user_id=当前用户`、`published_at=now()`、`clean_status='published'`、`review_status='pending'`，按 §2.2.2 在同一事务内同步写入 `achievement_tag(is_primary=true, method='human')`，插入 `match_dispatch(pending)` 并投递 Celery 在线全链路任务，返回 `200` `{ "achievement_id": "...", "run_id": "..." }`。

4. **`POST /api/v1/demands/create` 请求体**：
   - 必填：`title`、`pain_point`、`expected_solution`、`required_trl`（`1..9`）、`primary_tech_field`（来自 taxonomy）；
   - 可选：`technical_metrics`（`[{name, operator, value, unit}]`）、`budget_range`、`timeline`、`cooperation_modes`、`application_scenarios`、`region`（缺省 `'other'`）、`valid_until`（缺省 `今天 + 90 天`）。
   - 行为：生成 `dem_user_<uuid12>`，自动关联当前企业用户的 `app_user.enterprise_id`（若演示企业账号缺失则绑定 `ent_006`），按 §2.2.1 补齐 `status='active'`、`source_note='user_created'`、`is_simulated=false` 等 `NOT NULL` 字段，按 §2.2.2 在同一事务内同步写入 `demand.tech_fields` 与 `demand_tag(is_primary=true, method='human')`，插入 `match_dispatch(pending)` 并入队在线抽取+匹配，返回 `200` `{ "demand_id": "...", "run_id": "..." }`。


   - **S-19 Q1 契约增补（投递失败）：** 自由新建成果和需求接口的 HTTP `200` 响应 `data` 均增加必返 `dispatch_status: "submitted" | "retryable"`，与 `match_dispatch.dispatch_status` 的对应枚举值一致。`submitted` 表示成功投递；`retryable` 表示业务记录与 `match_dispatch` 已成功落库、但 Celery 投递失败，原 `run_id` 可通过 `POST /api/v1/pipeline-runs/{run_id}/retry` 恢复（成功返回 HTTP `202`）。此增补**仅适用** `/achievements/create` 与 `/demands/create`；存量绑定 `POST /achievements`、`POST /demands` 投递失败依旧返回 HTTP `503` 与统一错误信封。

5. **`PUT /api/v1/achievements/{achievement_id}` 与 `PUT /api/v1/demands/{demand_id}`**：
   - 权限校验：仅允许 `publisher_user_id === current_user.user_id`（否则 `40301`；记录不存在返回 `40401`）。
   - 更新语义：**采用部分更新（Patch-like PUT）**，缺省未传字段保持数据库原值；字段白名单与对应 `/create` 允许的可编辑业务字段一致，严禁客户端覆写 `publisher_user_id`、`created_at`、`reviewed_by`、`reviewed_at`、`review_status`、`dataset_version`、`is_simulated` 或系统生成 ID。
   - 变更判定与重算触发规则：
     - 成果核心匹配字段：`title_original`、`abstract_original`、`primary_tech_field`、`trl`、`application_scenarios`、`cooperation_modes`、`key_metrics`；
     - 需求核心匹配字段：`title`、`pain_point`、`expected_solution`、`primary_tech_field`、`required_trl`、`technical_metrics`、`application_scenarios`、`cooperation_modes`。
     - 若**无任何核心字段变化**（或仅修改 `budget_range` / `timeline` / `valid_until` / `source_url` 等非匹配核心字段，或提交内容与原值完全一致）：事务内保存非核心变更（若有），**不**置 `is_stale=true`，**不**投递重算任务，直接返回 `200` `{ "achievement_id" / "demand_id": "...", "run_id": null }`，避免浪费 LLM 额度。
     - 若**任一核心字段发生变化**：在同一一致性事务内更新主表及同步主标签（若 `primary_tech_field` 变更，需同步更新 `is_primary` 标签及 `demand.tech_fields`）、执行 `UPDATE match_score SET is_stale = true WHERE achievement_id = :id`（或 `demand_id = :id`，**绝不 `DELETE`**）、写入新 `match_dispatch` 并入队重算任务，返回 `200` `{ "achievement_id" / "demand_id": "...", "run_id": "<new_run_id>" }`。
     - Worker 重算成功后通过 `ON CONFLICT (match_id) DO UPDATE` 覆盖新分数并将对应匹配置回 `is_stale = false`；若任务失败，旧分数保持 `is_stale = true` 而不会被错误标记为最新结果。

---

### 3.3 在线抽取分阶段进度（扩展 `GET /api/v1/pipeline-runs/{run_id}`）

保持原响应结构兼容，在 `data` 中新增三个状态展示字段（存储于 `pipeline_run.config`）：

```json
{
  "run_id": "run_xxx",
  "stage": "match",
  "status": "running",
  "step": "embedding",
  "progress": 45,
  "step_message": "正在生成 1024 维语义向量并写入向量库...",
  "started_at": "2026-12-14T10:00:00Z",
  "finished_at": null
}
```

> 标准 `step` 枚举与进度映射：`queued (5)` → `extracting (25)` → `embedding (45)` → `matching_b2 (65)` → `reranking (80)` → `matching_p1 (92)` → `done (100)`；存量绑定跳过 `extracting/embedding`，直接从 `matching_b2` 开始。

**兼容规范**：上述三项进度字段为增量扩展，不对外公开 `input_count`、`output_count` 或内部 `error` 堆栈。对于历史任务或尚未初始化进度的任务，`step`、`progress`、`step_message` 均返回 `null`，由前端区分“暂无进度”与“0%”；任务失败阶段的内部异常细节不通过本接口对外返回。

---

### 3.4 公开资源检索拓展与评估单导出

1. **拓展列表筛选（完全兼容 `v0.1.2`）**：
   - 返回结构沿用 `{items, pagination}`，多个筛选条件按 `AND` 组合。
   - `GET /api/v1/achievements`：在原有 `keyword / tech_field / trl_min / trl_max / publication_year / publication_status` 基础上，新增可选参数 `cooperation_mode`、`review_status`（`approved|pending|needs_review|rejected`）及 `publication_status=published`（供大厅浏览已公开发布成果）。
   - `GET /api/v1/demands`：同步支持 `keyword`、`tech_field`、`trl_min`、`trl_max`、`cooperation_mode`、`publication_status`（`all|unpublished|published|mine`）。
   - **公开检索可见性口径（已冻结）**：
     - 公开大厅（`publication_status=published`）展示 `review_status IN ('approved', 'pending')` 的已发布条目（保证新发布记录即时可见、不阻塞演示），并**严格过滤掉 `rejected`** 条目；
     - `review_status === 'rejected'` 的成果**仅**本人查询 `publication_status=mine` 与管理员审核台（`GET /api/v1/admin/review-queue`）可见，普通公开检索传 `review_status=rejected` 且非本人/管理员范围时不得返回已驳回条目。
2. **新增评估单导出**：`GET /api/v1/matches/{match_id}/export?format=markdown`（公开读，支持 `?ranking=default|reranker`）：
   - 返回 `{ "filename": "match_report_<match_id>.md", "content_type": "text/markdown; charset=utf-8", "markdown": "# 产学研对接匹配评估单\n..." }`（由后端直接拼装分数、推荐理由、量化指标对照表、原文可追溯证据片段与四维风险及缓释建议）。
   - **导出权限与缺省回退口径（已冻结）**：可见性权限与 `GET /api/v1/matches/{match_id}` 保持完全一致（不存在的 `match_id` 返回 `40401`，不支持的 `format` 返回 `42201`）；导出的 Markdown 内容**严禁包含任何联系人姓名、邮箱或电话**；当匹配记录缺少 `risk`、`evidence`（如 B2 阶段或精排回退）或 `reranker_score` 为 `null` 时，在 Markdown 对应小节输出 `"待精排/暂缺"` 占位文本，**不得报错**。

---

### 3.5 匹配反馈接口（S-19 / S-22）

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| `POST` | `/api/v1/matches/{match_id}/feedback` | JWT | 提交或幂等更新本人对该匹配对的反馈 |
| `GET` | `/api/v1/matches/{match_id}/feedback` | JWT | 获取当前用户对该匹配的已有反馈（无则 `data: null`） |
| `GET` | `/api/v1/feedback/mine` | JWT | 分页查询本人提交的历史反馈 |

- **`POST /api/v1/matches/{match_id}/feedback` 规范**：
  - 请求体：`{ "rating": "useful|neutral|irrelevant", "reason_tags": ["trl_gap"], "comment": "可选补充说明（<=300字）" }`。
  - **权限口径（已冻结）**：允许**所有已登录用户**（`JWT` 认证通过，不限制必须是该匹配对的成果/需求发布方）对合法存在的 `match_id` 提交反馈；后端**严格从 JWT 提取 `user_id`**，禁止客户端传入或覆盖 `user_id` 代提交。
  - 校验与幂等：不存在的 `match_id` 返回 `40401`；`rating` / `reason_tags` 枚举非法或 `comment` 超过 300 字返回 `42201`；当 `rating === "irrelevant"` 且未提供 `reason_tags` 时允许通过但前端引导勾选；同用户同 `match_id` 通过 `ON CONFLICT (match_id, user_id) DO UPDATE` 幂等覆盖。
  - **历史保留口径**：配合 §2.2.3“编辑走 `UPSERT` 不走 `DELETE`”策略，`match_score` 重算时不会触发 `ON DELETE CASCADE`，历史反馈长期保留。
- **响应格式**：
  - `POST` 与 `GET /matches/{match_id}/feedback` 统一返回 `data`: `{ "feedback_id": "...", "match_id": "...", "user_id": "...", "rating": "...", "reason_tags": [...], "comment": "...|null", "created_at": "...", "updated_at": "..." }`；`GET` 无记录时返回 `data: null`。
  - `GET /api/v1/feedback/mine` 沿用 `{items, pagination}`，按 `updated_at DESC` 排序，默认 `page=1`、`page_size=20`。

---

### 3.6 合作意向补齐（附言、`closed` 激活与双口径联系披露）

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| `POST` | `/api/v1/intents` | 双方发布者 | 请求体新增可选字段 `"note": "string(<=300)"` |
| `POST` | `/api/v1/intents/{intent_id}/close` | 发起方或双方参与者 | 仅 `expressed` 态可撤回关闭为 `closed`，置 `closed_at=now()`，`contact_revealed=false` |
| `GET` | `/api/v1/intents/unread-count` | JWT | 返回待当前用户处理的收到意向数量 `{ "pending_confirm_count": 2 }` |
| `GET` | `/api/v1/intents/{intent_id}/contact` | 双方且 `confirmed` | **双口径返还联系信息** |

- **意向交互规范**：
  - `POST /api/v1/intents`：`note` 超过 300 字返回 `42201`；正常落库后在列表/详情响应中透出 `note` 与 `closed_at`。
  - `POST /api/v1/intents/{intent_id}/close`：仅允许状态转换 `expressed → closed`，置 `closed_at = now()`、`contact_revealed = false`；允许该意向的双方参与者（发起方或接收方）调用关闭，非相关方返回 `40301`，已处于 `closed` / `confirmed` / `declined` 态时返回 `40901`。
  - `GET /api/v1/intents/unread-count`：仅统计**当前用户作为接收方**且尚待处理的 `status = 'expressed'` 意向数量（**不计自己发起的记录**），返回 `{ "pending_confirm_count": <int> }`。
- **`GET /api/v1/intents/{intent_id}/contact` 双口径规范（完全向后兼容）**：
  - 前置校验：仅当意向存在（否则 `40401`）、当前用户为双方参与者之一且 `status === 'confirmed'` 且 `contact_revealed === true` 时返回联系方式（否则 `40301`）。
  - 保留旧版顶层结构 `{ intent_id, status, researcher_contact, enterprise_contact, is_simulated }`：
    - **顶层 `is_simulated`**：**仅当双方发布者均为演示账号（`app_user.is_demo === true`）时为 `true`；任一侧为真实注册用户（`app_user.is_demo === false`）时置为 `false`**。
    - **分侧对象 `researcher_contact` / `enterprise_contact`**：保留 `name`、`email`、`phone`，并各自补充 `is_simulated: boolean` 与可选 `organization: string | null`。
    - 若该侧发布者 `app_user.is_demo === true`：返回 mock 联系方式（如 `researcher@example.invalid` / `000-0000-0001`，企业侧 `enterprise@example.invalid` / `000-0000-0002`）且该侧 `is_simulated: true`；
    - 若该侧发布者为真实注册账号（`app_user.is_demo === false`）：返回其 `display_name`（映射为 `name`）、`organization`、`contact_email`（映射为 `email`，未填可为 `null`）、`contact_phone`（映射为 `phone`，未填可为 `null`）且该侧 `is_simulated: false`。
  - 混搭场景响应示例：
    ```json
    {
      "intent_id": "int_xxx",
      "status": "confirmed",
      "researcher_contact": {
        "name": "张研究员",
        "organization": "浙江大学能源学院",
        "email": "zhang@zju.edu.cn",
        "phone": null,
        "is_simulated": false
      },
      "enterprise_contact": {
        "name": "企业方演示联系人",
        "organization": "演示储能科技有限公司",
        "email": "enterprise@example.invalid",
        "phone": "000-0000-0002",
        "is_simulated": true
      },
      "is_simulated": false
    }
    ```

---

### 3.7 管理审核与运维监控后台（全部要求 `role === 'admin'`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/v1/admin/overview` | 返回总成果数（含 `needs_review` 数量）、总需求数、总匹配数、意向各状态统计、反馈各档位统计与近 24h 任务状态分布 |
| `GET` | `/api/v1/admin/review-queue` | 支持 `?review_status=needs_review\|pending\|approved\|rejected&page=1&page_size=20`，重点服务 61 条存量待复核及新发布条目 |
| `POST` | `/api/v1/admin/achievements/{achievement_id}/review` | 请求体 `{ "review_status": "approved|rejected", "primary_tech_field": "optional code", "trl": "optional 1..9", "review_note": "optional string" }`；同步更新 `achievement`、`achievement_tag` 与 `achievement_extraction` 并记审核人/时间 |
| `GET` | `/api/v1/admin/pipeline-runs` | 按 `status`（`running|partial|failed`）分页查看全局任务与 `match_dispatch` 错误信息 |
| `POST` | `/api/v1/admin/pipeline-runs/{run_id}/retry` | 管理员权限针对 `failed/partial` 任务**派生新 `new_run_id`** 重投并记录 `config.retry_of` |
| `GET` | `/api/v1/admin/reranker/status` | 返回当前 `RERANKER_ENABLED` 开关状态、脱敏后的模型标识/版本及最新离线/反馈重训评估摘要 |

**管理员查询接口响应字段补充（S-19 实现对齐）：**

以下接口均使用统一响应信封 `{code, message, data}`，字段名称保持 `snake_case`。

- `GET /api/v1/admin/overview`：
  - `data` 包含 `total_achievements`、`needs_review_count`、`total_demands`、`total_matches`。
  - `intent_status_counts` 包含 `expressed`、`confirmed`、`declined`、`closed`。
  - `feedback_rating_counts` 包含 `useful`、`neutral`、`irrelevant`。
  - `pipeline_runs_24h` 包含 `running`、`success`、`partial`、`failed`。

- `GET /api/v1/admin/review-queue`：
  - `data` 为 `{items, pagination}`。
  - 每项包含 `achievement_id`、`title_original`、`source`、`publication_year`、`review_status`、`publisher_user_id`、`published_at`、`reviewed_by`、`reviewed_at`、`review_note`。
  - 增补 `primary_tech_field` 与 `trl`，分别返回当前主技术领域和技术成熟度；无对应数据时返回 `null`。
  - 分页结构保持不变。

- `GET /api/v1/admin/pipeline-runs`：
  - `data` 为 `{items, pagination}`。
  - 每项包含 `run_id`、`stage`、`status`、`started_at`、`finished_at`、`object_type`、`object_id`、`dispatch_status`、`attempt_count`、`error_summary`。
  - `error_summary` 仅返回脱敏后的安全摘要，不暴露原始异常堆栈或敏感配置。

- `GET /api/v1/admin/reranker/status`：
  - `data` 包含 `enabled`、`model`、`version`、`supported_dataset_version`、`model_available`、`offline_evaluation`、`feedback_retraining`。
  - `offline_evaluation` 可为 `null`；有评测数据时包含 `pair_auc`、`b2_pair_auc`、`query_ndcg_at_10`、`b2_query_ndcg_at_10`、`query_pair_auc`、`b2_query_pair_auc`。
  - `feedback_retraining` 为可选对象或 `null`（S-22 接入：存在 `data/interim/s16_v2_metrics.json` 时返回脱敏对比摘要，含 `baseline_version`、`candidate_version`、`base_weak_rows`、`feedback_rows_used`、`intent_rows_used`、`excluded_eval_overlaps`、`v1_pair_auc`、`v2_pair_auc`、`pair_auc_delta`、`v1_query_pair_auc`、`v2_query_pair_auc`、`query_pair_auc_delta`、`v1_query_ndcg_at_10`、`v2_query_ndcg_at_10`、`query_ndcg_at_10_delta`；其中 `intent_rows_used` 对应 `audit.intent_pairs_used`，即未与显式反馈重叠、作为独立隐式正样本并入训练集的去重 `(demand, achievement)` 意向对数，不含用于加权已有显式正向反馈的重叠意向及 `declined`/`closed` 非正向意向；文件缺失时返回 `null`）。
  - 不向客户端暴露模型文件的服务器绝对路径。

- **权限边界**：所有 `/api/v1/admin/*` 接口统一使用 `require_role('admin')` 鉴权（未认证返回 `40101`，非管理员返回 `40301`）。管理员拥有全量审核与任务运维权限，但不得代替科研或企业账号发起或确认合作意向。
- **审核接口规范（`POST /api/v1/admin/achievements/{achievement_id}/review`）**：
  - 校验 `review_status`（仅 `approved` / `rejected`）、`primary_tech_field`（若传须命中 taxonomy）、`trl`（若传须为 `1..9`）、`review_note`（长度 `≤ 500` 字），非法输入返回 `42201`；成果不存在返回 `40401`。
  - 事务内写入 `reviewed_by = current_user.user_id`、`reviewed_at = now()`、`review_note`，同步更新 `achievement.review_status`；若传入 `primary_tech_field`，需先将原 `tech_field` 的 `is_primary=true` 记录置为 `false` 再 `UPSERT` 新主标签（`method='human'`、`review_status='approved'`）；若传入 `trl`，同步更新 `achievement_extraction.trl`。
  - 允许管理员重复审核以修正结果；**仅当 `primary_tech_field` 或 `trl` 发生实际变更时**，按 §2.2.3 将相关 `match_score` 置 `is_stale=true` 并触发重算任务（返回中可附 `run_id`，未重算时 `run_id: null`）。
- **管理员任务重试规范（`POST /api/v1/admin/pipeline-runs/{run_id}/retry`，派生新 `run_id`）**：
  - **与旧接口语义严格区分**：现有 `POST /api/v1/pipeline-runs/{run_id}/retry` 仅用于**投递阶段失败、Worker 尚未启动**（`match_dispatch.dispatch_status='retryable'` 且 `pipeline_run` 无记录）时的原 `run_id` 重投；管理员重试接口专门处理**已进入执行且终态为 `failed` 或 `partial`** 的任务。
  - **行为规范**：
    1. 校验原 `pipeline_run` 存在（不存在返回 `40401`）且 `status IN ('failed', 'partial')`（处于 `running` 或 `success` 返回 `40901`）。
    2. 从原 `match_dispatch` 取出 `(object_type, object_id, publisher_user_id)`，生成全新的 `new_run_id`（如 `run_<uuid12>`），写入新的 `match_dispatch` 记录并投递 Celery 任务。
    3. 新任务创建/更新 `pipeline_run` 时，在 `pipeline_run.config` JSONB 中写入 `"retry_of": "<original_run_id>"`。
    4. 返回 HTTP `202`，`data` 为：`{ "original_run_id": "...", "new_run_id": "...", "dispatch_status": "submitted" }`。
  - 原失败/部分成功记录完整留档可审计，不与旧重投语义冲突，亦不存在主键或状态覆盖冲突。
- **运维监控与脱敏规范**：
  - `GET /api/v1/admin/pipeline-runs` 维持 `{items, pagination}` 分页；错误摘要需做脱敏截断，不暴露服务器内部堆栈与敏感环境配置。
  - `GET /api/v1/admin/reranker/status` 返回 `RERANKER_ENABLED` 开关状态、模型名称/文件名与版本（不暴露服务器敏感绝对路径）、最新离线评测及反馈重训对比摘要。

---

## 4. 新增错误码规范（延续 `v0.1.2`）

| HTTP 状态码 | 业务码 `code` | 含义与触发场景 |
| :---: | :---: | --- |
| `413` | `41301` | 上传 PDF 文件超过 10 MB 上限 |
| `415` | `41501` | 不支持的上传文件类型（非 `application/pdf` / `.pdf`） |
| `502` | `50201` | 上游外部服务（OpenAlex DOI 查询或百炼 Qwen 解析）请求超时或响应异常 |

> 其余 `40001 / 40101 / 40301 / 40401 / 40901 / 42201 / 50001 / 50301` 与全局 `StarletteHTTPException` 处理器（PR #46）保持完全一致。

**实现一致性要求**：`backend/main.py` 中的 `StarletteHTTPException` 异常映射字典必须补齐 `413→41301`、`415→41501`、`502→50201`；异常响应体统一为 `{ "code": ..., "message": "...", "data": null }`，不改变现有 S-11 的 404/405 规则。

---

## 5. M1 冻结口径总览

### 5.1 四项工程联调硬性约束汇总

| # | 工程约束项 | 冻结要求 |
| :---: | --- | --- |
| 1 | 补齐 `0001_init.sql` 遗漏 `NOT NULL` 字段 | `achievement.language`（DOI 取 OpenAlex；手工/PDF 按中英占比自动判 `zh/en/mixed`，兜底 `unknown`）；`achievement.type`（未传写 `other`，DOI/PDF 预填 `article`）；`demand.status`（`/demands/create` 固定 `active`）；`demand.source_note`（`/demands/create` 固定 `user_created`） |
| 2 | 编辑重算（`PUT`）与 `match_feedback` 保留 | `PUT` 绝不 `DELETE` 旧 `match_score`，仅置 `is_stale=true`；Worker 重算改用 `ON CONFLICT (match_id) DO UPDATE` 覆盖分数与明细并置回 `is_stale=false`，保留现有 `ON DELETE CASCADE` 不变，历史反馈天然留存 |
| 3 | 管理员重试（`admin/pipeline-runs/{run_id}/retry`） | 仅针对 `failed/partial` 任务，读取原 `match_dispatch` 的 `(object_type, object_id, publisher_user_id)`，派生 `new_run_id` 建新 `match_dispatch` 并入队，在 `pipeline_run.config` 记录 `retry_of`，返回 `{original_run_id, new_run_id, dispatch_status}` |
| 4 | 初始主标签写库时机与 Worker 分工 | `/achievements/create` 与 `/demands/create` 在 API 事务内同步写入 `method='human'`、`is_primary=true` 主标签（及 `demand.tech_fields`）；后续 Worker 仅补充次标签、场景、合作模式、TRL/指标、画像与向量，不覆盖用户显式指定的主方向 |

### 5.2 十项业务口径拍板决议表

| # | 议题 | 最终冻结口径 |
| :---: | --- | --- |
| 1 | 成果缺省发表年份 | 未填时后端写当前年份（2026），前端不加额外“缺省年份”标识 |
| 2 | 需求有效期 `valid_until` | 未填时后端默认 `今天 + 90 天`，前端表单提示“默认有效期 90 天，可自定义” |
| 3 | 账号资料与联系方式 | 注册时 `contact_email` 与 `contact_phone` 至少填一项（否则 `42201`）；`PATCH /profile` 部分更新，传 `null` 或空串允许清空单项但不得两项同时为空 |
| 4 | 修改密码与旧 JWT | 不引入 Redis Token 黑名单，改密后不强制失效旧 JWT（2 小时自然过期）；前端改密成功后主动清本地 `sessionStorage` 跳登录页 |
| 5 | 匹配反馈权限 | 允许所有已登录用户对存在匹配提交/更新反馈（不限制必须是该对发布者）；严格取 JWT `user_id`，禁止代提交 |
| 6 | 反馈的历史保留 | 采用“编辑走 `UPSERT` 不走 `DELETE`”策略，保持 `ON DELETE CASCADE` 不变，反馈在重算时不丢失 |
| 7 | 管理员任务重试 | 采用“派生 `new_run_id` + `config.retry_of`”策略，保留失败历史用于审计，不复用已终态 `run_id` |
| 8 | 双联系人标识兼容 | 保留顶层 `is_simulated`（仅双方均为演示账号时为 `true`，任一侧为真实用户时为 `false`），同时在 `researcher_contact` / `enterprise_contact` 内各补 `is_simulated` 与可选 `organization` |
| 9 | `PUT` 编辑语义 | 部分更新（缺省字段保持原值）；仅文本/标签/TRL/指标任一核心字段变化时才置 `is_stale=true` 并触发重算；无核心变化直接返回 `200`（`run_id: null`） |
| 10 | 公开检索可见性与导出 | 公开大厅（`publication_status=published`）展示 `approved` 与 `pending`，过滤 `rejected`；`rejected` 仅本人（`mine`）与管理员审核台可见；评估单导出与 `GET /matches/{id}` 权限一致，不含联系方式，缺少 `risk/evidence` 时输出 `"待精排/暂缺"` 占位而不报错 |
