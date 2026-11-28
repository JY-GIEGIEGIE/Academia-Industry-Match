#!/usr/bin/env python3
"""S-16 real HTTP smoke test for dual-score reranker ranking.

Prerequisite: migration 0006 applied and the target match backfilled:

    python scripts/training/backfill_reranker_scores.py \
      --match-id match_dem_005_ach_openalex_W4200428349

Then run against a live API:

    python tests/smoke_test_s16_reranker.py
"""

from __future__ import annotations

import argparse
import sys

import httpx

BASE = "http://127.0.0.1:8000"
DEMAND_ID = "dem_005"
MATCH_ID = "match_dem_005_ach_openalex_W4200428349"

RESULTS: list[tuple[str, str]] = []
__test__ = False


def record(name: str, status: str, details: str = "") -> None:
    RESULTS.append((name, status))
    print(f"{status:4} | {name}")
    if details and status != "PASS":
        print(f"       {details}")


def check(name: str, condition: bool, details: str = "") -> bool:
    record(name, "PASS" if condition else "FAIL", details)
    return condition


def get(client: httpx.Client, path: str) -> dict | None:
    try:
        response = client.get(path)
        body = response.json()
    except (httpx.RequestError, ValueError) as exc:
        record(f"GET {path}", "FAIL", str(exc))
        return None
    if response.status_code != 200:
        record(
            f"GET {path}",
            "FAIL",
            f"HTTP {response.status_code}: {str(body)[:300]}",
        )
        return None
    record(f"GET {path}", "PASS")
    return body


def find_item(body: dict, match_id: str) -> dict | None:
    data = body.get("data") or {}
    items = data.get("items") or []
    return next((item for item in items if item.get("match_id") == match_id), None)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default=BASE)
    parser.add_argument("--demand-id", default=DEMAND_ID)
    parser.add_argument("--match-id", default=MATCH_ID)
    args = parser.parse_args()

    with httpx.Client(base_url=args.base, timeout=30) as client:
        default_body = get(
            client,
            f"/api/v1/demands/{args.demand_id}/matches?page=1&page_size=100",
        )
        reranker_body = get(
            client,
            f"/api/v1/demands/{args.demand_id}/matches"
            "?page=1&page_size=100&ranking=reranker",
        )
        detail_body = get(client, f"/api/v1/matches/{args.match_id}")
        reranker_detail_body = get(
            client,
            f"/api/v1/matches/{args.match_id}?ranking=reranker",
        )

        default_item = find_item(default_body, args.match_id) if default_body else None
        reranker_item = (
            find_item(reranker_body, args.match_id) if reranker_body else None
        )

        check(
            "Default list contains main match",
            default_item is not None,
            f"{args.match_id} not found in default ranking",
        )
        if default_item:
            check(
                "Default list uses total_score",
                default_item.get("ranking") == "default"
                and default_item.get("ranking_score")
                == default_item.get("total_score"),
            )
            check(
                "Default list exposes reranker_score",
                default_item.get("reranker_score") is not None,
                "reranker_score is null; run backfill",
            )

        check(
            "Reranker list contains main match",
            reranker_item is not None,
            f"{args.match_id} not found; run backfill or check ranking",
        )
        if reranker_item:
            check(
                "Reranker list uses reranker_score",
                reranker_item.get("ranking") == "reranker"
                and reranker_item.get("ranking_score")
                == reranker_item.get("reranker_score"),
            )
            check(
                "Reranker list preserves total_score",
                reranker_item.get("total_score") is not None,
            )

        if reranker_body:
            items = ((reranker_body.get("data") or {}).get("items")) or []
            check(
                "Reranker list filters null scores",
                all(item.get("reranker_score") is not None for item in items),
            )

        if detail_body:
            data = detail_body.get("data") or {}
            check(
                "Default detail uses total_score",
                data.get("ranking") == "default"
                and data.get("ranking_score") == data.get("total_score"),
            )
            check(
                "Default detail exposes reranker provenance",
                data.get("reranker_score") is not None
                and data.get("reranker_model") == "s16-hybrid"
                and data.get("reranker_version") == "s16-hybrid-v1",
            )

        if reranker_detail_body:
            data = reranker_detail_body.get("data") or {}
            check(
                "Reranker detail uses reranker_score",
                data.get("ranking") == "reranker"
                and data.get("ranking_score") == data.get("reranker_score"),
            )
            check(
                "Reranker detail preserves total_score",
                data.get("total_score") is not None,
            )

        min_score_body = get(
            client,
            f"/api/v1/demands/{args.demand_id}/matches"
            "?page=1&page_size=100&ranking=reranker&min_score=80",
        )
        if min_score_body:
            items = ((min_score_body.get("data") or {}).get("items")) or []
            check(
                "Reranker min_score applies to reranker_score",
                all(float(item.get("ranking_score") or 0) >= 80 for item in items),
            )

        bad = client.get(f"/api/v1/demands/{args.demand_id}/matches?ranking=unknown")
        check(
            "Invalid ranking returns 422",
            bad.status_code == 422,
            f"got {bad.status_code}",
        )

    passed = sum(status == "PASS" for _, status in RESULTS)
    failed = sum(status == "FAIL" for _, status in RESULTS)
    print("\n========== S-16 RERANKER SMOKE ==========")
    print("Passed: ", passed)
    print("Failed: ", failed)
    print("=========================================")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
