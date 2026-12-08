# scripts/dev

S-12 开发库与演示种子脚本。完整说明见
`docs/09-项目管理/开发库与部署说明_2026-11-25.md`。

```bash
# 1. 建 s2_mvp_20261125 并导入 v0.1.2
./.venv/Scripts/python.exe scripts/dev/create_dev_db.py --zip "D:/path/to/S-08_v0.1.2_2026-11-23.zip"

# 2. 两个演示账号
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
