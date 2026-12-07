#!/usr/bin/env python3
"""一键初始化开发库：建库 → 迁移 0001–0007 → 演示账号（→ 全量数据）。

默认档只做前三件事，能在完全空的数据库上跑通，用于新环境、CI 与压测库。
`--full` 额外导入 v0.1.2 全量数据；本地没有数据时明确报错，不会静默建一个空库。

可重复执行：库已存在则复用，迁移幂等，账号按 user_id upsert。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DATA_SCRIPT_DIR = PROJECT_ROOT / "scripts" / "data"
for _p in (str(PROJECT_ROOT), str(_DATA_SCRIPT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from backend.db_guard import database_name, describe_protection  # noqa: E402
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
DATASET_VERSION = "v0.1.2"
PROCESSED_DIR = PROJECT_ROOT / "data" / "processed"
EVAL_DIR = PROJECT_ROOT / "data" / "eval"
MANIFEST_DIR = PROJECT_ROOT / "data" / "manifests"

# 全量档导入 v0.1.2。load_db 的默认路径指向 v0.1，所以这里逐个显式传，
# 缺任何一个都不能算「数据就绪」。
FULL_DATA_FILES = {
    "achievements": PROCESSED_DIR / "achievements_clean_v0.1.2.jsonl",
    "demands": PROCESSED_DIR / "demands_v0.1.2.jsonl",
    "enterprises": PROCESSED_DIR / "enterprises_v0.1.2.jsonl",
    "embeddings": PROCESSED_DIR / "embeddings_v0.1.2.jsonl",
    "labeled": PROCESSED_DIR / "achievements_labeled_v0.1.2.jsonl",
    "profiles": PROCESSED_DIR / "capability_profiles_v0.1.2.jsonl",
    "queries": EVAL_DIR / "retrieval_queries_v0.1.2.jsonl",
    "pairs": EVAL_DIR / "pair_labels_v0.1.2.jsonl",
    "manifest": MANIFEST_DIR / "private_data_v0.1.2.json",
}


def missing_full_data() -> list[Path]:
    """Paths the full import needs but the workspace does not have."""
    return [path for path in FULL_DATA_FILES.values() if not path.exists()]


def import_full_data(dsn: str) -> None:
    """Delegate the actual load to the existing loader; it owns the format details."""
    cmd = [
        sys.executable,
        str(_DATA_SCRIPT_DIR / "load_db.py"),
        "--dsn", dsn,
        "--dataset-version", DATASET_VERSION,
        # 不传的话，loader 的默认值是 v0.1 的报告与清单，会被 v0.1.2 的导入覆盖
        "--report", str(MANIFEST_DIR / f"load_report_{DATASET_VERSION}.md"),
        "--import-manifest", str(MANIFEST_DIR / f"import_{DATASET_VERSION}.json"),
    ]
    for flag, path in FULL_DATA_FILES.items():
        cmd.extend([f"--{flag}", str(path)])
    subprocess.run(cmd, check=True)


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
    parser.add_argument("--full", action="store_true",
                        help="also import the v0.1.2 dataset; fails loudly when data is absent")
    parser.add_argument("--allow-non-dev", action="store_true",
                        help="deprecated: any name outside READONLY_PROTECTED_DBS is "
                             "allowed now; this flag cannot override the protected list")
    args = parser.parse_args()

    env = load_env()
    password = (
        args.password
        or os.environ.get("DEMO_PASSWORD")
        or env.get("DEMO_PASSWORD")
        or DEFAULT_PASSWORD
    )
    dsn = args.dsn or dsn_for_db(args.db_name, env)

    # 以 DSN 里的库名为准：--db-name 只用于拼默认 DSN，实际写入的是 DSN 指向的库。
    target_db = database_name(dsn)
    if target_db != args.db_name:
        print(
            f"note: --db-name={args.db_name} differs from the DSN database "
            f"{target_db}; using the DSN"
        )
    ensure_dev_db(target_db, args.allow_non_dev)
    print(f"target: {redact_dsn(dsn)}")
    print(describe_protection())

    # 全量档先确认数据在场，再动手：缺数据时库里不留任何半成品。
    if args.full:
        missing = missing_full_data()
        if missing:
            print(f"\n全量数据未就绪，未做任何改动。缺少：", file=sys.stderr)
            for path in missing:
                print(f"  - {path}", file=sys.stderr)
            print(
                "  从群文件取 S-08_v0.1.2_2026-11-23.zip，解压到 data/processed/ 后重跑；"
                "只想要可登录的空库请去掉 --full。",
                file=sys.stderr,
            )
            return 2

    total = 4 if args.full else 3

    print(f"\n[1/{total}] 数据库")
    create_database(
        dsn,
        target_db,
        recreate=False,
        allow_non_dev=args.allow_non_dev,
    )

    print(f"\n[2/{total}] 迁移")
    db = Database(dsn)
    try:
        apply_migrations(db)
    finally:
        db.close()

    print(f"\n[3/{total}] 演示账号")
    seed_accounts(dsn, password)

    if args.full:
        print(f"\n[4/{total}] 全量数据（{DATASET_VERSION}）")
        import_full_data(dsn)

    print("\n初始化完成。接下来：")
    print("  docker compose up -d")
    print("  http://127.0.0.1:8080/ 用 research_demo / enterprise_demo / admin_demo 登录")
    print(f"  密码：{password}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
