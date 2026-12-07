"""数据库写入保护。

判据是「目标库是否在只读保护名单里」，而不是「库名是否以某个前缀开头」。
第二轮用 `s2_mvp_*` 前缀挡住所有非演示库，代价是新建压测库、CI 库都要改代码；
真实诉求只是别写进只读验收库，所以改成显式黑名单。

名单由 `READONLY_PROTECTED_DBS` 提供，逗号分隔、可追加，默认包含验收库。
"""

from __future__ import annotations

import os
from urllib.parse import urlparse

DEFAULT_PROTECTED_DBS: tuple[str, ...] = ("s08_v012_20261123",)


def database_name(dsn: str) -> str:
    """Database name exactly as libpq would resolve it.

    urlparse alone is wrong here: libpq honours `?dbname=`, keyword/value DSNs
    (`host=h dbname=x`) and percent-encoding, so a guard built on the URL path
    can be bypassed by pointing at the protected database through any of those.
    Falling back to urlparse when psycopg is missing would silently reopen that
    hole, so a missing dependency is an error instead.
    """
    try:
        from psycopg.conninfo import conninfo_to_dict
    except ImportError as exc:  # pragma: no cover - psycopg is a runtime dependency
        raise RuntimeError(
            "psycopg is required to resolve the database name safely; a URL-path "
            "fallback would let ?dbname= and keyword/value DSNs bypass the guard"
        ) from exc

    try:
        return (conninfo_to_dict(dsn).get("dbname") or "").strip()
    except Exception:  # noqa: BLE001 - malformed DSN still yields a name to reject
        return urlparse(dsn).path.lstrip("/")


def protected_databases(env: dict[str, str] | None = None) -> tuple[str, ...]:
    """Default protected databases plus whatever the environment adds."""
    source = os.environ if env is None else env
    raw = source.get("READONLY_PROTECTED_DBS", "")
    extra = [name.strip() for name in raw.split(",") if name.strip()]
    # dict.fromkeys keeps the order while dropping duplicates
    return tuple(dict.fromkeys(DEFAULT_PROTECTED_DBS + tuple(extra)))


def describe_protection(env: dict[str, str] | None = None) -> str:
    """One-line summary for startup logs."""
    return "readonly protected dbs: " + ", ".join(protected_databases(env))


def assert_writable_db(dsn: str, env: dict[str, str] | None = None) -> str:
    """Return the database name, or raise when it is read-only protected."""
    name = database_name(dsn)
    protected = protected_databases(env)
    if not name:
        raise RuntimeError("DATABASE_URL 缺少数据库名")
    if name in protected:
        raise RuntimeError(
            f"拒绝写入只读保护库 {name}；当前保护名单：{', '.join(protected)}。"
            "确实要写入请从 READONLY_PROTECTED_DBS 中移除它。"
        )
    return name
