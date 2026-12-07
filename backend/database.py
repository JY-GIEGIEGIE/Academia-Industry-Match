# ============================================================
# PostgreSQL 数据库连接与会话管理
#
# 功能说明：
# 1. 从 .env 读取 PostgreSQL 数据库连接配置
# 2. 使用 SQLAlchemy 2 和 psycopg 建立数据库连接
# 3. 启用 pool_pre_ping 检测失效连接
# 4. 创建统一的数据库 Session 工厂
# 5. 通过 FastAPI Depends 提供数据库会话
# 6. 在请求结束后自动关闭会话，释放连接资源
#
# 开发数据库：s2_mvp_20261125
# ============================================================

import os
import sys
from urllib.parse import urlparse

from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.db_guard import assert_writable_db, describe_protection

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is not set in .env")

# 只读保护库在这里被挡住；其余库名不再限制前缀。
database_name = assert_writable_db(DATABASE_URL)
print(describe_protection(), file=sys.stderr, flush=True)

# SQLAlchemy requires the psycopg driver explicitly.
if DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace(
        "postgresql://",
        "postgresql+psycopg://",
        1
    )

engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True
)

SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    autocommit=False
)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
