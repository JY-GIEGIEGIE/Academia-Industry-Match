-- migrations/0007_v1_product_features.sql
-- S-17 / v1.0.0：用户注册与 RBAC（含 admin）、真实联系方式、演示账号标记、
-- 成果自由新建（user_manual / user_pdf）与审核留痕、意向附言与关闭、匹配反馈采集。
-- 契约：《数据API契约增量 v0.3.0（冻结版_2026-12-09）》§2（M1 冻结生效，100% 向后兼容 v0.1.2）。
--
-- 企业注册兜底口径：enterprise 的 industry / size / region / main_business 四列均为
-- NOT NULL，而注册表单只提供机构名与可选行业、区域。BE1 实现 POST /auth/register 时按
--   industry = 'other'，region = 'other'，size = 'small'，main_business = 机构名
-- 写入，后续由 PATCH /auth/profile 补全。
--
-- 幂等：apply_migrations 每次导入都会重跑全部文件，因此所有 DDL 必须可重复执行。

BEGIN;

-- ---------------------------------------------------------------------------
-- app_user：机构、企业档案、联系方式、演示标记
-- ---------------------------------------------------------------------------
ALTER TABLE app_user
    ADD COLUMN IF NOT EXISTS organization   TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS enterprise_id  TEXT
        REFERENCES enterprise(enterprise_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS contact_email  TEXT,
    ADD COLUMN IF NOT EXISTS contact_phone  TEXT,
    ADD COLUMN IF NOT EXISTS is_demo        BOOLEAN NOT NULL DEFAULT false;

-- role 的 CHECK 建在 0004 的表定义里，名字由 PostgreSQL 自动生成（app_user_role_check）。
-- 按定义内容匹配后删除，再补一个显式命名的约束，避免新旧约束并存导致 admin 仍被拒。
DO $$
DECLARE
    target record;
BEGIN
    FOR target IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'app_user'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%role = ANY%'
    LOOP
        EXECUTE format('ALTER TABLE app_user DROP CONSTRAINT %I', target.conname);
    END LOOP;
END $$;

-- 兜底：若上面的文本匹配没命中（例如 PostgreSQL 改了 get_constraintdef 的格式），
-- 显式删一次同名约束，保证下面的 ADD 不会因「already exists」而失败。
ALTER TABLE app_user DROP CONSTRAINT IF EXISTS app_user_role_check;

ALTER TABLE app_user
    ADD CONSTRAINT app_user_role_check
    CHECK (role IN ('researcher', 'enterprise', 'admin'));

-- ---------------------------------------------------------------------------
-- achievement：用户来源与审核留痕
-- ---------------------------------------------------------------------------
ALTER TABLE achievement
    ADD COLUMN IF NOT EXISTS reviewed_by TEXT
        REFERENCES app_user(user_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS review_note TEXT;

-- 同上：source 的 CHECK 来自 0001，按内容匹配删除后重建。
DO $$
DECLARE
    target record;
BEGIN
    FOR target IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'achievement'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%source = ANY%'
    LOOP
        EXECUTE format('ALTER TABLE achievement DROP CONSTRAINT %I', target.conname);
    END LOOP;
END $$;

ALTER TABLE achievement DROP CONSTRAINT IF EXISTS achievement_source_check;

ALTER TABLE achievement
    ADD CONSTRAINT achievement_source_check
    CHECK (source IN ('openalex', 'arxiv', 'cnipa', 'user_manual', 'user_pdf'));

-- 0001 把年份写死在 2000–2026，2027 年起用户新建成果会直接撞约束。
-- 放宽到 1900–2100：够用且不需要每年改迁移。
-- 先按定义内容匹配删除，避免约束名与预期不符时放宽静默失效。
DO $$
DECLARE
    target record;
BEGIN
    FOR target IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'achievement'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%publication_year%'
    LOOP
        EXECUTE format('ALTER TABLE achievement DROP CONSTRAINT %I', target.conname);
    END LOOP;
END $$;

ALTER TABLE achievement
    DROP CONSTRAINT IF EXISTS achievement_publication_year_check;
ALTER TABLE achievement
    ADD CONSTRAINT achievement_publication_year_check
    CHECK (publication_year BETWEEN 1900 AND 2100);

-- ---------------------------------------------------------------------------
-- intent：附言与主动关闭（status 枚举已含 closed，无需改动）
-- ---------------------------------------------------------------------------
ALTER TABLE intent
    ADD COLUMN IF NOT EXISTS note      TEXT,
    ADD COLUMN IF NOT EXISTS closed_at TIMESTAMPTZ;

-- ---------------------------------------------------------------------------
-- match_feedback：匹配反馈采集
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS match_feedback (
    feedback_id TEXT PRIMARY KEY,

    match_id    TEXT NOT NULL
        REFERENCES match_score(match_id) ON DELETE CASCADE,

    user_id     TEXT NOT NULL
        REFERENCES app_user(user_id) ON DELETE CASCADE,

    rating      TEXT NOT NULL
        CHECK (rating IN ('useful', 'neutral', 'irrelevant')),

    reason_tags JSONB NOT NULL DEFAULT '[]'::jsonb,
    comment     TEXT,

    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),

    CONSTRAINT uq_match_feedback_user UNIQUE (match_id, user_id)
);

-- 契约 v0.3.0 §2.4 明确要求 match_id 与 (rating, updated_at) 两个索引。
-- match_id 虽被唯一约束的前缀覆盖，仍按契约保留；user_id 是补充（删父行时避免全表扫）。
CREATE INDEX IF NOT EXISTS ix_match_feedback_match
    ON match_feedback (match_id);

CREATE INDEX IF NOT EXISTS ix_match_feedback_user
    ON match_feedback (user_id);

CREATE INDEX IF NOT EXISTS ix_match_feedback_rating
    ON match_feedback (rating, updated_at DESC);

-- ---------------------------------------------------------------------------
-- S-17 运维索引：管理员的两类高频查询
-- ---------------------------------------------------------------------------
CREATE INDEX IF NOT EXISTS ix_achievement_review_queue
    ON achievement (review_status, published_at DESC);

CREATE INDEX IF NOT EXISTS ix_pipeline_run_status_started
    ON pipeline_run (status, started_at DESC);

-- ---------------------------------------------------------------------------
-- 契约 §2.1 口径回填：三个预置演示账号必须是 is_demo = true。
-- 列默认值只覆盖新插入的行；存量库跑完本迁移后也必须满足该口径，
-- 不能依赖随后是否执行 seed_demo（漏跑会让演示账号按真实用户披露联系方式）。
-- 空库上这三个 user_id 尚不存在，影响 0 行；重复执行影响 0 行。
-- ---------------------------------------------------------------------------
UPDATE app_user
   SET is_demo = true
 WHERE user_id IN ('user_research_demo', 'user_enterprise_demo', 'user_admin_demo')
   AND is_demo = false;

COMMIT;
