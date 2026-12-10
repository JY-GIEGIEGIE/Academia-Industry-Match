"""Check the v0.1.2 development database against the frozen acceptance counts."""

from __future__ import annotations

import argparse
import re
import sys

import psycopg

try:  # direct script execution: python scripts/dev/check_dev_db.py
    from common import (
        DEFAULT_DB_NAME,
        EXPECTED_COUNTS,
        EXPECTED_NEEDS_REVIEW,
        EXPECTED_PRIMARY_TECH_FIELDS,
        EXPECTED_USERS,
        TAG_DIMENSION_COUNTS,
        dsn_for_db,
        load_env,
        redact_dsn,
    )
except ModuleNotFoundError:  # module execution: python -m scripts.dev.check_dev_db
    from .common import (
        DEFAULT_DB_NAME,
        EXPECTED_COUNTS,
        EXPECTED_NEEDS_REVIEW,
        EXPECTED_PRIMARY_TECH_FIELDS,
        EXPECTED_USERS,
        TAG_DIMENSION_COUNTS,
        dsn_for_db,
        load_env,
        redact_dsn,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-name", default=DEFAULT_DB_NAME)
    parser.add_argument("--dsn", default=None)
    parser.add_argument("--skip-users", action="store_true", help="run before seed_demo.py")
    parser.add_argument("--require-binding", action="store_true",
                        help="require one bound achievement and one bound demand")
    parser.add_argument("--require-unbound", action="store_true",
                        help="require both demo accounts to have no bound records")
    parser.add_argument("--expect-achievement-id", default=None,
                        help="also require this achievement to be bound to user_research_demo")
    parser.add_argument("--expect-demand-id", default=None,
                        help="also require this demand to be bound to user_enterprise_demo")
    parser.add_argument("--expect-unbound-achievement-id", default=None,
                        help="require this achievement to have no publisher/published_at")
    parser.add_argument("--expect-unbound-demand-id", default=None,
                        help="require this demand to have no publisher/published_at")
    parser.add_argument("--require-dispatch", action="store_true",
                        help="require the match_dispatch table and its expected columns")
    parser.add_argument("--expect-v1", action="store_true",
                        help="require the 0007 v1.0.0 columns, table, indexes and enums")
    parser.add_argument("--skip-data-checks", action="store_true",
                        help="skip row counts, tag breakdown and consistency checks; "
                             "use on an empty database")
    args = parser.parse_args()
    if args.require_binding and args.require_unbound:
        parser.error("--require-binding and --require-unbound are mutually exclusive")

    dsn = args.dsn or dsn_for_db(args.db_name, load_env())
    print(f"target: {redact_dsn(dsn)}")
    failures: list[str] = []
    with psycopg.connect(dsn, connect_timeout=10) as conn:
        def one(sql: str, params: tuple = ()) -> int:
            return int(conn.execute(sql, params).fetchone()[0])

        if args.skip_data_checks:
            print("\ndata checks: skipped (--skip-data-checks)")
        else:
            print("\ncounts")
            for table, expected in EXPECTED_COUNTS.items():
                actual = one(f"SELECT count(*) FROM {table}")
                ok = actual == expected
                print(f"  {table:24} {actual:>5} / {expected:<5} {'OK' if ok else 'FAIL'}")
                if not ok:
                    failures.append(f"{table}: {actual} != {expected}")

            print("\ntag breakdown")
            rows = dict(
                conn.execute(
                    "SELECT dimension, count(*) FROM achievement_tag GROUP BY dimension"
                ).fetchall()
            )
            for dimension, expected in TAG_DIMENSION_COUNTS.items():
                actual = int(rows.get(dimension, 0))
                ok = actual == expected
                print(f"  {dimension:24} {actual:>5} / {expected:<5} {'OK' if ok else 'FAIL'}")
                if not ok:
                    failures.append(f"achievement_tag.{dimension}: {actual} != {expected}")

            checks = {
                "primary tech_field": (
                    one("SELECT count(DISTINCT achievement_id) FROM achievement_tag "
                        "WHERE dimension = 'tech_field' AND is_primary"),
                    EXPECTED_PRIMARY_TECH_FIELDS,
                ),
                "needs_review": (
                    one("SELECT count(*) FROM achievement_extraction WHERE review_status = 'needs_review'"),
                    EXPECTED_NEEDS_REVIEW,
                ),
                "embedding dim=1024": (
                    one("SELECT count(*) FROM embedding WHERE dim = 1024"),
                    EXPECTED_COUNTS["embedding"],
                ),
            }
            print("\nconsistency")
            for label, (actual, expected) in checks.items():
                ok = actual == expected
                print(f"  {label:24} {actual:>5} / {expected:<5} {'OK' if ok else 'FAIL'}")
                if not ok:
                    failures.append(f"{label}: {actual} != {expected}")

        has_users = bool(
            conn.execute("SELECT to_regclass('public.app_user') IS NOT NULL").fetchone()[0]
        )
        if not args.skip_users:
            users = one("SELECT count(*) FROM app_user") if has_users else 0
            note = "" if has_users else " (table missing)"
            # 空库上 EXPECTED_USERS 必然不满足，降级为信息项；库内已有账号时仍按
            # 契约断言，否则 CI 用 --skip-data-checks 就再也测不到账号数。
            if args.skip_data_checks and users == 0:
                print(f"  {'app_user (informational)':24} {users:>5}{note}")
            else:
                print(f"  {'app_user':24} {users:>5} / {EXPECTED_USERS:<5} {'OK' if users == EXPECTED_USERS else 'FAIL'}{note}")
                if users != EXPECTED_USERS:
                    failures.append(f"app_user: {users} != {EXPECTED_USERS}")

        has_intent = bool(
            conn.execute("SELECT to_regclass('public.intent') IS NOT NULL").fetchone()[0]
        )
        if has_intent:
            intents = one("SELECT count(*) FROM intent")
            print(f"  {'intent (informational)':24} {intents:>5}")
        else:
            print(f"  {'intent (informational)':24} {'n/a':>5} (table missing)")

        has_dispatch = bool(
            conn.execute("SELECT to_regclass('public.match_dispatch') IS NOT NULL").fetchone()[0]
        )
        required_dispatch_cols = {
            "run_id", "object_type", "object_id", "publisher_user_id",
            "dispatch_status", "attempt_count", "last_error",
            "claimed_at", "submitted_at", "created_at", "updated_at",
        }
        if has_dispatch:
            dispatch_cols = {
                row[0] for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = 'match_dispatch'"
                ).fetchall()
            }
            missing_cols = sorted(required_dispatch_cols - dispatch_cols)
            dispatch_count = one("SELECT count(*) FROM match_dispatch")
            note = "" if not missing_cols else f" (missing: {', '.join(missing_cols)})"
            print(f"  {'match_dispatch':24} {dispatch_count:>5}{note}")
            if args.require_dispatch and missing_cols:
                failures.append(
                    f"match_dispatch: missing columns {', '.join(missing_cols)}"
                )
        else:
            print(f"  {'match_dispatch':24} {'n/a':>5} (table missing)")
            if args.require_dispatch:
                failures.append("match_dispatch: table missing")

        if args.expect_v1:
            print("\nv1.0.0 底座（0007）")
            required_columns = {
                "app_user": {
                    "organization", "enterprise_id", "contact_email",
                    "contact_phone", "is_demo",
                },
                "achievement": {"reviewed_by", "reviewed_at", "review_note"},
                "intent": {"note", "closed_at"},
            }
            for table, expected_cols in required_columns.items():
                existing_cols = {
                    row[0] for row in conn.execute(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = 'public' AND table_name = %s",
                        (table,),
                    ).fetchall()
                }
                missing_cols = sorted(expected_cols - existing_cols)
                if missing_cols:
                    print(f"  {table + ' cols':24} FAIL (missing: {', '.join(missing_cols)})")
                    failures.append(f"{table}: missing columns {', '.join(missing_cols)}")
                else:
                    print(f"  {table + ' cols':24} {len(expected_cols):>5} OK")

            has_feedback = bool(
                conn.execute(
                    "SELECT to_regclass('public.match_feedback') IS NOT NULL"
                ).fetchone()[0]
            )
            print(f"  {'match_feedback':24} {'OK' if has_feedback else 'FAIL':>5}")
            if not has_feedback:
                failures.append("match_feedback: table missing")

            expected_indexes = {
                "ix_match_feedback_match",
                "ix_match_feedback_user",
                "ix_match_feedback_rating",
                "ix_achievement_review_queue",
                "ix_pipeline_run_status_started",
            }
            actual_indexes = {
                row[0] for row in conn.execute(
                    "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"
                ).fetchall()
            }
            missing_indexes = sorted(expected_indexes - actual_indexes)
            if missing_indexes:
                print(f"  {'v1 indexes':24} FAIL (missing: {', '.join(missing_indexes)})")
                failures.append(f"indexes missing: {', '.join(missing_indexes)}")
            else:
                print(f"  {'v1 indexes':24} {len(expected_indexes):>5} OK")

            # 契约 §2.1：三个预置演示账号必须是 is_demo = true，否则联系方式
            # 披露会把它们当成真实用户。三态区分：列缺失或库内无账号 → n/a；
            # 已有账号但演示号缺失/未标记 → FAIL。
            demo_usernames = ("research_demo", "enterprise_demo", "admin_demo")
            has_demo_flag = bool(
                conn.execute(
                    "SELECT count(*) FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = 'app_user' "
                    "AND column_name = 'is_demo'"
                ).fetchone()[0]
            )
            if not has_users or not has_demo_flag:
                reason = "app_user missing" if not has_users else "is_demo missing"
                print(f"  {'demo accounts':24} {'n/a':>5} ({reason})")
            else:
                total_users = one("SELECT count(*) FROM app_user")
                demo_rows = dict(
                    conn.execute(
                        "SELECT username, is_demo FROM app_user WHERE username = ANY(%s)",
                        (list(demo_usernames),),
                    ).fetchall()
                )
                if not demo_rows and total_users == 0:
                    print(f"  {'demo accounts':24} {'n/a':>5} (not seeded)")
                elif not demo_rows:
                    print(f"  {'demo accounts':24} FAIL (none of the three exist)")
                    failures.append("demo accounts: none of the three exist")
                else:
                    missing = sorted(set(demo_usernames) - set(demo_rows))
                    unflagged = sorted(name for name, flag in demo_rows.items() if not flag)
                    if missing or unflagged:
                        detail = []
                        if missing:
                            detail.append(f"missing: {', '.join(missing)}")
                        if unflagged:
                            detail.append(f"not marked: {', '.join(unflagged)}")
                        print(f"  {'demo accounts':24} FAIL ({'; '.join(detail)})")
                        failures.append(f"demo accounts: {'; '.join(detail)}")
                    else:
                        print(f"  {'demo accounts':24} {len(demo_rows):>5} OK")

            if not has_users:
                for label in ("role allows admin", "source allows user", "enterprise fk"):
                    print(f"  {label:24} {'n/a':>5} (app_user missing)")
            else:
                role_defs = [
                    row[0] or "" for row in conn.execute(
                        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE conrelid = 'app_user'::regclass AND contype = 'c' "
                        "AND pg_get_constraintdef(oid) LIKE '%role%'"
                    ).fetchall()
                ]
                role_ok = any("'admin'" in definition for definition in role_defs)
                print(f"  {'role allows admin':24} {'OK' if role_ok else 'FAIL':>5}")
                if not role_ok:
                    failures.append("app_user.role: admin is not allowed")

                demo_default = conn.execute(
                    "SELECT column_default FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = 'app_user' "
                    "AND column_name = 'is_demo'"
                ).fetchone()
                if demo_default is None:
                    print(f"  {'is_demo default false':24} {'n/a':>5} (column missing)")
                else:
                    default_text = (demo_default[0] or "").strip()
                    default_ok = bool(
                        re.fullmatch(r"'?false'?(::boolean)?", default_text, re.IGNORECASE)
                    )
                    print(f"  {'is_demo default false':24} {'OK' if default_ok else 'FAIL':>5}")
                    if not default_ok:
                        failures.append("app_user.is_demo: default is not false")

                has_achievement = bool(
                    conn.execute(
                        "SELECT to_regclass('public.achievement') IS NOT NULL"
                    ).fetchone()[0]
                )
                if not has_achievement:
                    print(f"  {'source allows user':24} {'n/a':>5} (achievement missing)")
                else:
                    source_defs = [
                        row[0] or "" for row in conn.execute(
                            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                            "WHERE conrelid = 'achievement'::regclass AND contype = 'c' "
                            "AND pg_get_constraintdef(oid) LIKE '%source%'"
                        ).fetchall()
                    ]
                    # 只看定义串里是否出现两个词，会被"再加一个条件"的约束绕过；
                    # 解析出允许值集合，要求恰好等于契约规定的五个。
                    allowed_sources: set[str] = set()
                    for definition in source_defs:
                        allowed_sources |= set(re.findall(r"'([^']+)'", definition))
                    source_ok = allowed_sources == {
                        "openalex", "arxiv", "cnipa", "user_manual", "user_pdf",
                    }
                    print(f"  {'source allows user':24} {'OK' if source_ok else 'FAIL':>5}")
                    if not source_ok:
                        failures.append(
                            "achievement.source: allowed values are "
                            f"{sorted(allowed_sources)}"
                        )

                    year_defs = [
                        row[0] or "" for row in conn.execute(
                            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                            "WHERE conrelid = 'achievement'::regclass AND contype = 'c' "
                            "AND pg_get_constraintdef(oid) LIKE '%publication_year%'"
                        ).fetchall()
                    ]
                    # 除了两个边界，约束里不能再叠加别的条件（<>、OR、NOT），
                    # 否则"看起来有 1900 和 2100"但仍会拒掉合法年份。
                    year_ok = any(
                        "1900" in definition
                        and "2100" in definition
                        and not re.search(r"<>|!=|\bNOT\b|\bOR\b", definition, re.IGNORECASE)
                        for definition in year_defs
                    )
                    print(f"  {'year range 1900-2100':24} {'OK' if year_ok else 'FAIL':>5}")
                    if not year_ok:
                        failures.append(
                            "achievement.publication_year: range is not 1900-2100"
                        )

                if not args.skip_users:
                    if one("SELECT count(*) FROM app_user") == 0:
                        print(f"  {'admin account':24} {'n/a':>5} (no users)")
                    else:
                        admin_count = one("SELECT count(*) FROM app_user WHERE role = 'admin'")
                        print(f"  {'admin account':24} {admin_count:>5} {'OK' if admin_count >= 1 else 'FAIL'}")
                        if admin_count < 1:
                            failures.append("app_user: no admin account")

                fk_defs = [
                    row[0] or "" for row in conn.execute(
                        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE conrelid = 'app_user'::regclass AND contype = 'f' "
                        "AND pg_get_constraintdef(oid) LIKE '%enterprise%'"
                    ).fetchall()
                ]
                fk_ok = any("SET NULL" in definition for definition in fk_defs)
                print(f"  {'enterprise fk':24} {'OK' if fk_ok else 'FAIL':>5}")
                if not fk_ok:
                    failures.append("app_user.enterprise_id: ON DELETE SET NULL missing")

            if has_feedback:
                unique_defs = [
                    row[0] or "" for row in conn.execute(
                        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE conrelid = 'match_feedback'::regclass AND contype = 'u'"
                    ).fetchall()
                ]
                unique_ok = any(
                    "match_id" in definition and "user_id" in definition
                    for definition in unique_defs
                )
                print(f"  {'feedback unique':24} {'OK' if unique_ok else 'FAIL':>5}")
                if not unique_ok:
                    failures.append("match_feedback: unique (match_id, user_id) missing")

                rating_defs = [
                    row[0] or "" for row in conn.execute(
                        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE conrelid = 'match_feedback'::regclass AND contype = 'c' "
                        "AND pg_get_constraintdef(oid) LIKE '%rating%'"
                    ).fetchall()
                ]
                rating_ok = any(
                    "'useful'" in definition and "'irrelevant'" in definition
                    for definition in rating_defs
                )
                print(f"  {'rating enum':24} {'OK' if rating_ok else 'FAIL':>5}")
                if not rating_ok:
                    failures.append("match_feedback: rating enum incomplete")

        has_publisher_a = bool(
            conn.execute(
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'achievement' "
                "AND column_name = 'publisher_user_id'"
            ).fetchone()[0]
        )
        has_publisher_d = bool(
            conn.execute(
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'demand' "
                "AND column_name = 'publisher_user_id'"
            ).fetchone()[0]
        )
        has_binding = has_users and has_publisher_a and has_publisher_d
        if has_binding:
            bound_a = one(
                "SELECT count(*) FROM achievement "
                "WHERE publisher_user_id = 'user_research_demo'"
            )
            bound_d = one(
                "SELECT count(*) FROM demand "
                "WHERE publisher_user_id = 'user_enterprise_demo'"
            )
            valid_a = one(
                "SELECT count(*) FROM achievement a "
                "JOIN app_user u ON u.user_id = a.publisher_user_id "
                "WHERE a.publisher_user_id = 'user_research_demo' "
                "AND a.published_at IS NOT NULL AND u.role = 'researcher'"
            )
            valid_d = one(
                "SELECT count(*) FROM demand d "
                "JOIN app_user u ON u.user_id = d.publisher_user_id "
                "WHERE d.publisher_user_id = 'user_enterprise_demo' "
                "AND d.published_at IS NOT NULL AND u.role = 'enterprise'"
            )
            print(f"  {'bound achievement':24} {bound_a:>5} / {1:<5} "
                  f"{'OK' if bound_a == 1 else 'WARN'}")
            print(f"  {'bound demand':24} {bound_d:>5} / {1:<5} "
                  f"{'OK' if bound_d == 1 else 'WARN'}")
            print(f"  {'valid researcher bind':24} {valid_a:>5} / {1:<5} "
                  f"{'OK' if valid_a == 1 else 'WARN'}")
            print(f"  {'valid enterprise bind':24} {valid_d:>5} / {1:<5} "
                  f"{'OK' if valid_d == 1 else 'WARN'}")
            actual_a = conn.execute(
                "SELECT achievement_id, publisher_user_id FROM achievement "
                "WHERE publisher_user_id IS NOT NULL ORDER BY 1"
            ).fetchall()
            actual_d = conn.execute(
                "SELECT demand_id, publisher_user_id FROM demand "
                "WHERE publisher_user_id IS NOT NULL ORDER BY 1"
            ).fetchall()
            print(f"  {'bound ids':24} achievement={actual_a} demand={actual_d}")
            if args.expect_achievement_id:
                expected_a = one(
                    "SELECT count(*) FROM achievement "
                    "WHERE achievement_id = %s AND publisher_user_id = 'user_research_demo' "
                    "AND published_at IS NOT NULL",
                    (args.expect_achievement_id,),
                )
                print(f"  {'expected achievement':24} {expected_a:>5} / {1:<5} "
                      f"{'OK' if expected_a == 1 else 'FAIL'}")
                if expected_a != 1:
                    failures.append(
                        f"expected achievement binding missing: {args.expect_achievement_id}"
                    )
            if args.expect_demand_id:
                expected_d = one(
                    "SELECT count(*) FROM demand "
                    "WHERE demand_id = %s AND publisher_user_id = 'user_enterprise_demo' "
                    "AND published_at IS NOT NULL",
                    (args.expect_demand_id,),
                )
                print(f"  {'expected demand':24} {expected_d:>5} / {1:<5} "
                      f"{'OK' if expected_d == 1 else 'FAIL'}")
                if expected_d != 1:
                    failures.append(
                        f"expected demand binding missing: {args.expect_demand_id}"
                    )
            if args.expect_unbound_achievement_id:
                expected_unbound_a = one(
                    "SELECT count(*) FROM achievement "
                    "WHERE achievement_id = %s AND publisher_user_id IS NULL "
                    "AND published_at IS NULL",
                    (args.expect_unbound_achievement_id,),
                )
                print(f"  {'expected unbound a':24} {expected_unbound_a:>5} / {1:<5} "
                      f"{'OK' if expected_unbound_a == 1 else 'FAIL'}")
                if expected_unbound_a != 1:
                    failures.append(
                        "expected achievement is not unbound: "
                        f"{args.expect_unbound_achievement_id}"
                    )
            if args.expect_unbound_demand_id:
                expected_unbound_d = one(
                    "SELECT count(*) FROM demand "
                    "WHERE demand_id = %s AND publisher_user_id IS NULL "
                    "AND published_at IS NULL",
                    (args.expect_unbound_demand_id,),
                )
                print(f"  {'expected unbound d':24} {expected_unbound_d:>5} / {1:<5} "
                      f"{'OK' if expected_unbound_d == 1 else 'FAIL'}")
                if expected_unbound_d != 1:
                    failures.append(
                        "expected demand is not unbound: "
                        f"{args.expect_unbound_demand_id}"
                    )
            if args.require_binding and (
                bound_a != 1 or bound_d != 1 or valid_a != 1 or valid_d != 1
            ):
                failures.append(
                    "demo binding: "
                    f"achievement={bound_a}/{valid_a}, demand={bound_d}/{valid_d}, expected 1/1"
                )
            if args.require_unbound and (
                bound_a != 0 or bound_d != 0 or valid_a != 0 or valid_d != 0
            ):
                failures.append(
                    "demo binding: expected unbound, "
                    f"achievement={bound_a}/{valid_a}, demand={bound_d}/{valid_d}"
                )
        else:
            print(f"  {'demo binding':24} {'n/a':>5} (app_user/publisher columns missing)")
            if (
                args.require_binding
                or args.require_unbound
                or args.expect_achievement_id
                or args.expect_demand_id
                or args.expect_unbound_achievement_id
                or args.expect_unbound_demand_id
            ):
                failures.append("demo binding: app_user or publisher columns missing")

    if failures:
        print("\nFAILED")
        for failure in failures:
            print("  -", failure)
        return 1
    print("\nALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
