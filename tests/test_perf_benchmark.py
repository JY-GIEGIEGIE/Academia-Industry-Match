# ============================================================
# 压测脚本的纯函数测试
#
# 功能说明：
# 1. 验证分位数计算（空输入、单值、排序）
# 2. 验证报告表格包含约定的列与百分比格式
#
# 测试方式：pytest 纯函数测试，不启动服务、不发请求
# 测试文件：tests/test_perf_benchmark.py
# ============================================================

from tests.perf_benchmark import percentile, render_report


def test_percentile_handles_empty():
    assert percentile([], 0.95) == 0.0


def test_percentile_single_value():
    assert percentile([12.5], 0.50) == 12.5
    assert percentile([12.5], 0.99) == 12.5


def test_percentile_uses_sorted_order():
    values = [5.0, 1.0, 3.0, 4.0, 2.0]
    assert percentile(values, 0.50) == 3.0
    assert percentile(values, 0.95) == 5.0


def test_render_report_contains_columns_and_rate():
    runs = [
        {
            "endpoint": "login",
            "concurrency": 10,
            "duration_s": 60.0,
            "total": 100,
            "ok": 99,
            "client_error": 0,
            "server_error": 1,
            "timeout": 0,
            "p50_ms": 12.0,
            "p95_ms": 40.0,
            "p99_ms": 80.0,
            "avg_ms": 18.0,
            "error_rate": 0.01,
        }
    ]
    text = render_report(runs)
    for column in ("endpoint", "conc", "p50", "p95", "p99", "err"):
        assert column in text
    assert "login" in text
    assert "1.00%" in text
