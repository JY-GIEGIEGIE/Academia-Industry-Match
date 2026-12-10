# ============================================================
# 数据库写入保护测试
#
# 功能说明：
# 1. 验证只读保护库被拒绝，错误信息含库名
# 2. 验证任意命名的普通库放行（不再限制 s2_mvp_ 前缀）
# 3. 验证 READONLY_PROTECTED_DBS 可追加，且不会覆盖默认值
# 4. 验证缺少库名时报错
#
# 测试方式：pytest 纯函数测试，不连接数据库
# 测试文件：tests/test_db_guard.py
# ============================================================

import pytest

from backend.db_guard import (
    DEFAULT_PROTECTED_DBS,
    assert_writable_db,
    database_name,
    describe_protection,
    protected_databases,
)


def test_database_name_extraction():
    assert (
        database_name("postgresql://aim:pw@127.0.0.1:5433/s2_mvp_20261125")
        == "s2_mvp_20261125"
    )
    assert database_name("postgresql://aim:pw@db:5432/") == ""


def test_readonly_database_is_rejected(monkeypatch):
    monkeypatch.delenv("READONLY_PROTECTED_DBS", raising=False)
    with pytest.raises(RuntimeError) as exc:
        assert_writable_db("postgresql://aim:pw@127.0.0.1:5433/s08_v012_20261123")
    assert "s08_v012_20261123" in str(exc.value)


def test_arbitrary_database_name_is_allowed(monkeypatch):
    monkeypatch.delenv("READONLY_PROTECTED_DBS", raising=False)
    # 压测库不使用 s2_mvp_ 前缀，这正是第二轮被误挡的场景
    name = assert_writable_db("postgresql://aim:pw@127.0.0.1:5433/s2_perf_20261220")
    assert name == "s2_perf_20261220"


def test_env_var_adds_protected_database(monkeypatch):
    monkeypatch.setenv("READONLY_PROTECTED_DBS", "prod_demo,another_db")
    with pytest.raises(RuntimeError):
        assert_writable_db("postgresql://aim:pw@127.0.0.1:5433/prod_demo")
    with pytest.raises(RuntimeError):
        assert_writable_db("postgresql://aim:pw@127.0.0.1:5433/another_db")
    # 默认验收库仍然受保护
    with pytest.raises(RuntimeError):
        assert_writable_db("postgresql://aim:pw@127.0.0.1:5433/s08_v012_20261123")


def test_env_var_does_not_replace_defaults(monkeypatch):
    monkeypatch.setenv("READONLY_PROTECTED_DBS", "extra_db")
    names = protected_databases()
    assert DEFAULT_PROTECTED_DBS[0] in names
    assert "extra_db" in names


def test_missing_database_name_is_rejected(monkeypatch):
    monkeypatch.delenv("READONLY_PROTECTED_DBS", raising=False)
    with pytest.raises(RuntimeError):
        assert_writable_db("postgresql://aim:pw@127.0.0.1:5433/")


def test_describe_protection_lists_defaults(monkeypatch):
    monkeypatch.delenv("READONLY_PROTECTED_DBS", raising=False)
    text = describe_protection()
    assert text.startswith("readonly protected dbs: ")
    assert DEFAULT_PROTECTED_DBS[0] in text


def test_libpq_dsn_variants_cannot_bypass_the_guard(monkeypatch):
    """A URL-path-only check is bypassable; libpq resolves these to the protected db."""
    monkeypatch.delenv("READONLY_PROTECTED_DBS", raising=False)
    variants = [
        # ?dbname= overrides the path
        "postgresql://aim:pw@db:5432/postgres?dbname=s08_v012_20261123",
        # keyword/value DSN has no URL path at all
        "host=db port=5432 user=aim dbname=s08_v012_20261123",
        # percent-encoded database name
        "postgresql://aim:pw@db:5432/%73%30%38_v012_20261123",
    ]
    for dsn in variants:
        assert database_name(dsn) == "s08_v012_20261123", dsn
        with pytest.raises(RuntimeError):
            assert_writable_db(dsn)
