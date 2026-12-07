#!/usr/bin/env python3
"""一键初始化开发库：建库 → 迁移 0001–0007 → 演示账号。

默认档只做这三件事，能在完全空的数据库上跑通，用于新环境、CI 与压测库。
完整档（导入 v0.1.2 全量数据）是这条命令的另一个开关，不在本档内。

可重复执行：库已存在则复用，迁移幂等，账号按 user_id upsert。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DATA_SCRIPT_DIR = PROJECT_ROOT / "scripts" / "data"
for _p in (str(PROJECT_ROOT), str(_DATA_SCRIPT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from scripts.data.load_db import Database, apply_migrations  # noqa: E402
from scripts.dev.common import (  # noqa: E402
    DEFAULT_DB_NAME,
    dsn_for_db,
    ensure_dev_db,
    load_env,
    redact_dsn,
)
from scripts.dev.create_dev_db import create_database  # noqa: E402

DEFAULT_PASSWORD = "demo1234"


def seed_accounts(dsn: str, password: str) -> None:
    """Upsert the three demo accounts; requires the 0007 columns."""
    import psycopg

    from scripts.dev.seed_demo import ACCOUNTS, upsert_account

    with psycopg.connect(dsn, connect_timeout=10) as conn:
        for account in ACCOUNTS:
            upsert_account(conn, account, password, reset=False)
        conn.commit()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-name", default=DEFAULT_DB_NAME)
    parser.add_argument("--dsn", default=None)
    parser.add_argument("--password", default=None,
                        help=f"demo account password (default: {DEFAULT_PASSWORD})")
    parser.add_argument("--allow-non-dev", action="store_true",
                        help="allow a database name that is not a development database")
    args = parser.parse_args()

    env = load_env()
    password = (
        args.password
        or os.environ.get("DEMO_PASSWORD")
        or env.get("DEMO_PASSWORD")
        or DEFAULT_PASSWORD
    )
    dsn = args.dsn or dsn_for_db(args.db_name, env)

    ensure_dev_db(args.db_name, args.allow_non_dev)
    print(f"target: {redact_dsn(dsn)}")

    print("\n[1/3] 数据库")
    create_database(
        dsn,
        args.db_name,
        recreate=False,
        allow_non_dev=args.allow_non_dev,
    )

    print("\n[2/3] 迁移")
    db = Database(dsn)
    try:
        apply_migrations(db)
    finally:
        db.close()

    print("\n[3/3] 演示账号")
    seed_accounts(dsn, password)

    print("\n初始化完成。接下来：")
    print("  docker compose up -d")
    print("  http://127.0.0.1:8080/ 用 research_demo / enterprise_demo / admin_demo 登录")
    print(f"  密码：{password}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
