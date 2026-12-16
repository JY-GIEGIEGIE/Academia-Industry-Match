# scripts/dev

S-12 开发库与演示种子脚本。完整说明见
`docs/09-项目管理/开发库与部署说明_2026-11-25.md`。

## 日常验证入口 `scripts/dev/test.sh`

日常三种验证收在三个子命令里，命令本体只存在脚本中（Git Bash 与 Linux 通用；
Git Bash 下脚本自己用 `pwd -W` 取挂载路径，不需要手写 `MSYS_NO_PATHCONV`）。

```bash
bash scripts/dev/test.sh                  # 无参数 = pytest 子命令
bash scripts/dev/test.sh pytest -k auth   # 额外参数原样传给 pytest
bash scripts/dev/test.sh db               # 开发库 v1 断言（--expect-v1）
bash scripts/dev/test.sh db --db-name s2_scratch_20261201
bash scripts/dev/test.sh hygiene          # 行尾 + 旧口径，CI 同款
bash scripts/dev/test.sh --help           # 权威说明：子命令与默认值
```

- `pytest`（默认）：在 `api` 容器里跑 `python -m pytest -q`，把仓库源码挂到 `/app`
  （必须挂载，否则容器内 conftest 找不到依赖），并注入
  `DATABASE_URL=postgresql://<user>:<pw>@db:5432/<库名>`；退出码原样透传。
- `db`：同一容器里跑 `scripts/dev/check_dev_db.py --expect-v1`，默认库
  `s2_mvp_20261125`，用 `--db-name NAME` 覆盖。**不接受裸 DSN**——连接串由脚本拼，
  使用者只提供库名。
- `hygiene`：直接调 `python scripts/repo_hygiene_check.py`，不额外包装；容器里没有
  git，这一条在宿主机或 CI 上跑。
- 库名与凭据：默认读 `.env` 的 `DEV_DB_NAME` / `POSTGRES_USER` / `POSTGRES_PASSWORD`
  （与 `docker-compose.yml` 的插值口径一致），缺省退到 `s2_mvp_20261125` / `aim` /
  `change-me-local-dev`。
- 需要换 docker 或 python 时用 `DOCKER_BIN` / `PYTHON_BIN`。

常见失败：

- **容器未起 / 连不上 db**：`db` 与 `pytest` 都通过 compose 进 `db:5432`，先
  `docker compose up -d db`（或 `docker compose up -d`）。报 `could not translate
  host name "db"` 或 `connection refused` 都是这一条。
- **库不存在**：`db` 子命令报 `database "xxx" does not exist` 时，先建库
  `./.venv/Scripts/python.exe scripts/dev/create_dev_db.py ...`（见下文），或确认真要
  对 `--db-name` 指定的那个库跑断言。
- **容器里 conftest 找不到依赖 / ImportError**：镜像比 `requirements.txt` 旧，
  `docker compose build api` 后重跑（`pytest` 挂载的是源码，但依赖在镜像里）。
- **Git Bash 路径被改写**：脚本已设 `MSYS_NO_PATHCONV=1`；自己手写 docker 命令时才
  需要加，不要在脚本外再拼一份。

```bash
# 1. 建 s2_mvp_20261125 并导入 v0.1.2
./.venv/Scripts/python.exe scripts/dev/create_dev_db.py --zip "D:/path/to/S-08_v0.1.2_2026-11-23.zip"

# 2. 三个演示账号
./.venv/Scripts/python.exe scripts/dev/seed_demo.py

# 3. Gate 1 前临时绑定（仅开发态；不是最终演示状态）
./.venv/Scripts/python.exe scripts/dev/seed_demo.py \
  --achievement-id ach_openalex_W4200428349 --demand-id dem_005

# 4. Gate 1：解绑主演示对，确认真实发布前未绑定
./.venv/Scripts/python.exe scripts/dev/seed_demo.py \
  --unbind --achievement-id ach_openalex_W4200428349 --demand-id dem_005
./.venv/Scripts/python.exe scripts/dev/check_dev_db.py --require-unbound \
  --expect-unbound-achievement-id ach_openalex_W4200428349 \
  --expect-unbound-demand-id dem_005 --require-dispatch

# 5. 两个账号通过 S-14/S-11 真实发布主演示对；匹配完成后检查绑定
./.venv/Scripts/python.exe scripts/dev/check_dev_db.py --require-binding \
  --expect-achievement-id ach_openalex_W4200428349 \
  --expect-demand-id dem_005 --require-dispatch
```

- 默认从仓库 `.env` 的 `DATABASE_URL` 派生连接，只替换库名。
- **写库保护口径（权威，其它文档请引用本节而非复制）**：`backend/db_guard.py` 用 `READONLY_PROTECTED_DBS` 黑名单保护只读库，默认是冻结验收库 `s08_v012_20261123`，可用环境变量追加。名单内的库一律拒绝写入，没有任何覆盖开关；`--allow-non-dev` 已降级为兼容参数，不再改变判断。名单外的库名不限制前缀——压测库、CI 库可直接使用，无需改代码。`--recreate` 同样受此约束。
- `--recreate` 会删开发库；受保护名单内的库一律拒绝重建，其余库名不限制前缀。
- 验收库 `s08_v012_20261123` 不要写入。
- Gate 1 成功后保留真实发布状态，不再执行 `--unbind`、`--reset-derived`、`--recreate` 或 `docker compose down -v`。
- Gate 1 失败优先恢复 Gate 1 前 `pg_dump` 快照；没有快照时用 `--unbind --reset-derived` 清理主演示对象相关匹配和 pair 意向，再重绑临时状态。不要只 `--unbind` 后直接重绑。

## 提交前检查（pre-commit）

仓库根目录的 `.pre-commit-config.yaml` 挂两个本地钩子（`repo: local`，不拉外部仓库、不联网），每次 `git commit` 在秒级内跑完：

1. `repo-hygiene`：直接调用 `python scripts/repo_hygiene_check.py --staged`，检查即将提交的索引里有没有 CRLF blob、有没有已废弃的写库保护措辞。
2. `python-compileall`：对改动过的 `backend/`、`scripts/`、`tests/` 下的 `.py` 直接执行 `python -m compileall -q`，拦语法错误。

**不含 pytest**：测试入口要起容器，耗时以分钟计，挂上去只会让人用 `--no-verify` 绕过。

安装（每个克隆一次，在仓库根目录执行）：

```bash
python -m pip install pre-commit
pre-commit install
```

手动跑全部钩子（不提交）：

```bash
pre-commit run --all-files
```

**未安装时的行为**：没有执行 `pre-commit install` 时 git 不会调用任何钩子，`git commit` 照常通过，本地不会有任何提示；问题要等推送后由 CI 报出来。也就是说新克隆后必须装一次，否则你以为有护栏，其实没有。`git commit --no-verify` 同样会跳过钩子，CI 仍是最终兜底。

注意：`pre-commit install` 写的是仓库共享的 `.git/hooks/pre-commit`，主仓库和所有 worktree 共用这一份；在一个 worktree 安装后，其他 worktree 也会执行同一个钩子（各自读自己工作目录下的配置）。
