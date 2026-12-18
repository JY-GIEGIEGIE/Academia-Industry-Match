#!/usr/bin/env python3
"""接口压测：延迟分位数与错误率。

只读端点跑多档并发；写端点默认不跑，必须显式开启，因为 `POST /intents` 会落库。
结果同时输出 JSON 与文本，供《系统测试报告》引用。
超时（默认 10 秒）与 5xx 计入错误率；4xx 视为业务响应（例如重复创建意向），单独统计。

用法：
    # 冒烟：低并发、3 秒，用于 CI 或改动后快速自查（只读，安全）
    python tests/perf_benchmark.py --base-url http://127.0.0.1:18001 --smoke

    # 正式：三档并发、每档 60 秒，只读端点
    python tests/perf_benchmark.py --base-url http://127.0.0.1:18001 \
        --concurrency 10,50,100 --duration 60 \
        --json-out docs/09-项目管理/证据/perf_benchmark.json

    # 含写端点：必须指向压测库（初始化脚本建出的 s2_perf_*），不要打演示库
    python tests/perf_benchmark.py --base-url http://127.0.0.1:18002 \
        --with-write --write-concurrency 5 --write-duration 30
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import statistics
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

try:
    import httpx
except ImportError:  # 纯函数（percentile / render_report）及其单测不需要它
    httpx = None  # type: ignore[assignment]

DEFAULT_DEMAND = "dem_005"
DEFAULT_ACHIEVEMENT = "ach_openalex_W4200428349"
DEFAULT_USER = "research_demo"
DEFAULT_PASSWORD = "demo1234"
DEFAULT_TIMEOUT = 10.0


def percentile(values: list[float], ratio: float) -> float:
    """Nearest-rank percentile; empty input yields 0."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = math.ceil(ratio * len(ordered))
    return ordered[min(len(ordered) - 1, max(0, rank - 1))]


async def run_load(
    *,
    name: str,
    request: Callable[[httpx.AsyncClient], Any],
    concurrency: int,
    duration: float,
    timeout: float,
) -> dict[str, Any]:
    """Keep `concurrency` requests in flight until `duration` elapses."""
    latencies: list[float] = []
    counters = {"ok": 0, "client_error": 0, "server_error": 0, "timeout": 0}

    async with httpx.AsyncClient(timeout=timeout) as client:
        # Start the clock after the client is set up: on Windows the first
        # AsyncClient() takes ~4s (SSL context), which swallows smoke's 3s.
        deadline = time.monotonic() + duration

        async def worker() -> None:
            while time.monotonic() < deadline:
                started = time.perf_counter()
                try:
                    response = await request(client)
                except (httpx.TimeoutException, httpx.TransportError):
                    counters["timeout"] += 1
                    # 超时也要计入延迟，否则全超时的档会报出 p50=0ms 这种误导数字
                    latencies.append((time.perf_counter() - started) * 1000)
                    continue
                latencies.append((time.perf_counter() - started) * 1000)
                if response.status_code >= 500:
                    counters["server_error"] += 1
                elif response.status_code >= 400:
                    counters["client_error"] += 1
                else:
                    counters["ok"] += 1

        await asyncio.gather(*(worker() for _ in range(concurrency)))

    total = sum(counters.values())
    failed = counters["server_error"] + counters["timeout"]
    return {
        "endpoint": name,
        "concurrency": concurrency,
        "duration_s": duration,
        "total": total,
        "ok": counters["ok"],
        "client_error": counters["client_error"],
        "server_error": counters["server_error"],
        "timeout": counters["timeout"],
        "p50_ms": round(percentile(latencies, 0.50), 2),
        "p95_ms": round(percentile(latencies, 0.95), 2),
        "p99_ms": round(percentile(latencies, 0.99), 2),
        "avg_ms": round(statistics.fmean(latencies), 2) if latencies else 0.0,
        "error_rate": round(failed / total, 4) if total else 0.0,
    }


async def login(client: httpx.AsyncClient, base_url: str, user: str, password: str) -> str:
    response = await client.post(
        f"{base_url}/api/v1/auth/login",
        json={"username": user, "password": password},
    )
    response.raise_for_status()
    return response.json()["data"]["token"]


def build_endpoints(
    base_url: str,
    token: str,
    demand_id: str,
    user: str,
    password: str,
) -> list[tuple[str, Callable[[httpx.AsyncClient], Any]]]:
    auth = {"Authorization": f"Bearer {token}"}
    return [
        (
            "login",
            lambda c: c.post(
                f"{base_url}/api/v1/auth/login",
                json={"username": user, "password": password},
            ),
        ),
        (
            "demands_list",
            lambda c: c.get(
                f"{base_url}/api/v1/demands",
                params={"page": 1, "page_size": 20},
                headers=auth,
            ),
        ),
        (
            "matches_detail",
            lambda c: c.get(
                f"{base_url}/api/v1/demands/{demand_id}/matches",
                params={"page": 1, "page_size": 5},
                headers=auth,
            ),
        ),
        (
            "achievements_search",
            lambda c: c.get(
                f"{base_url}/api/v1/achievements",
                params={"keyword": "电解质", "page": 1, "page_size": 10},
                headers=auth,
            ),
        ),
    ]


def build_write_endpoint(
    base_url: str, token: str, demand_id: str, achievement_id: str
) -> tuple[str, Callable[[httpx.AsyncClient], Any]]:
    auth = {"Authorization": f"Bearer {token}"}
    return (
        "intent_create",
        lambda c: c.post(
            f"{base_url}/api/v1/intents",
            json={"demand_id": demand_id, "achievement_id": achievement_id},
            headers=auth,
        ),
    )


def render_report(runs: list[dict[str, Any]]) -> str:
    header = (
        f"{'endpoint':22}{'conc':>5}{'total':>8}{'ok':>7}{'4xx':>6}"
        f"{'5xx':>5}{'tout':>6}{'p50':>9}{'p95':>9}{'p99':>9}{'err':>8}"
    )
    lines = [header, "-" * len(header)]
    for run in runs:
        lines.append(
            f"{run['endpoint']:22}{run['concurrency']:>5}{run['total']:>8}"
            f"{run['ok']:>7}{run['client_error']:>6}{run['server_error']:>5}"
            f"{run['timeout']:>6}{run['p50_ms']:>9.1f}{run['p95_ms']:>9.1f}"
            f"{run['p99_ms']:>9.1f}{run['error_rate'] * 100:>7.2f}%"
        )
    return "\n".join(lines)


async def main_async(args: argparse.Namespace) -> int:
    if httpx is None:
        print("需要 httpx 才能压测（pip install httpx）", file=sys.stderr)
        return 2
    base_url = args.base_url.rstrip("/")
    concurrency_levels = [int(value) for value in args.concurrency.split(",") if value.strip()]
    timeout = float(args.timeout)

    async with httpx.AsyncClient(timeout=timeout) as client:
        try:
            token = await login(client, base_url, args.user, args.password)
        except Exception as exc:  # noqa: BLE001 - fail fast with a readable message
            print(f"登录失败，无法开始压测：{exc}", file=sys.stderr)
            return 2

    endpoints = build_endpoints(
        base_url, token, args.demand, args.user, args.password
    )
    runs: list[dict[str, Any]] = []
    for name, request in endpoints:
        for level in concurrency_levels:
            print(f"  {name} @ concurrency={level} ...", flush=True)
            runs.append(
                await run_load(
                    name=name,
                    request=request,
                    concurrency=level,
                    duration=args.duration,
                    timeout=timeout,
                )
            )

    if args.with_write:
        name, request = build_write_endpoint(
            base_url, token, args.demand, args.achievement
        )
        print(f"  {name} @ concurrency={args.write_concurrency} ...", flush=True)
        runs.append(
            await run_load(
                name=name,
                request=request,
                concurrency=args.write_concurrency,
                duration=args.write_duration,
                timeout=timeout,
            )
        )

    report = render_report(runs)
    print("\n" + report)
    if args.text_out:
        text_path = Path(args.text_out)
        text_path.parent.mkdir(parents=True, exist_ok=True)
        header = (
            f"base_url: {base_url}\n"
            f"generated_at: {datetime.now(UTC).isoformat()}\n"
            f"write_endpoints: {args.with_write}\n\n"
        )
        text_path.write_text(header + report + "\n", encoding="utf-8")
        print(f"\n文本报告已写入 {text_path}")

    if args.json_out:
        payload = {
            "base_url": base_url,
            "generated_at": datetime.now(UTC).isoformat(),
            "write_endpoints": args.with_write,
            "runs": runs,
        }
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nJSON 已写入 {out}")

    # 冒烟模式只保证脚本能跑通，不对性能下结论
    if args.smoke:
        return 0
    worst = max((run["error_rate"] for run in runs), default=0.0)
    return 1 if worst > args.max_error_rate else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--user", default=DEFAULT_USER)
    parser.add_argument("--password", default=DEFAULT_PASSWORD)
    parser.add_argument("--demand", default=DEFAULT_DEMAND,
                        help="demand used by matches_detail and intent_create")
    parser.add_argument("--achievement", default=DEFAULT_ACHIEVEMENT,
                        help="achievement used by intent_create")
    parser.add_argument("--concurrency", default="10,50,100",
                        help="comma separated levels for read endpoints")
    parser.add_argument("--duration", type=float, default=60.0,
                        help="seconds per read run")
    parser.add_argument("--write-concurrency", type=int, default=5)
    parser.add_argument("--write-duration", type=float, default=30.0)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT,
                        help="per-request timeout; timeouts count as errors")
    parser.add_argument("--with-write", action="store_true",
                        help="also exercise intent creation; only point this at a perf database")
    parser.add_argument("--max-error-rate", type=float, default=0.01,
                        help="exit 1 when any run exceeds this rate")
    parser.add_argument("--smoke", action="store_true",
                        help="2 workers, 3 seconds, no verdict on performance")
    parser.add_argument("--json-out", default=None)
    parser.add_argument("--text-out", default=None,
                        help="write the same table to a text file for the report")
    args = parser.parse_args()

    if args.smoke:
        args.concurrency = "2"
        args.duration = 3.0
        args.write_concurrency = 2
        args.write_duration = 3.0

    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
