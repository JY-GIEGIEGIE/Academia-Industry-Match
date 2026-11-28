
# ============================================================
# S-11 / S-13 后端 API 真实集成冒烟测试
#
# 功能说明：
# 1. 验证科研端与企业端登录及 JWT 身份认证
# 2. 验证成果、需求及标签查询
# 3. 验证双向匹配结果与匹配对象的一致性
# 4. 验证双方合作意向的一致性
# 5. 验证已确认合作意向的模拟联系人访问
# 6. 可选验证已有 Celery pipeline_run 状态
# 7. 在终端显示 PASS / FAIL / SKIP 及最终统计
#
# 测试方式：真实 HTTP 请求，不使用 MagicMock
# 数据安全：只读业务操作，不修改共享 S-13 数据
# ============================================================

import argparse
import os
import sys
from getpass import getpass

import httpx


BASE = "http://127.0.0.1:8000"

ACHIEVEMENT_ID = "ach_openalex_W4200428349"
DEMAND_ID = "dem_005"

RESULTS = []


# ============================================================
# 测试结果记录
# ============================================================

def record(name, status, details=""):
    RESULTS.append((name, status))

    print(f"{status:4} | {name}")

    if details and status != "PASS":
        print(f"       {details}")


def check(name, condition, details=""):
    record(
        name,
        "PASS" if condition else "FAIL",
        details,
    )
    return condition


def skip(name, reason):
    record(name, "SKIP", reason)


# ============================================================
# HTTP 请求工具
# ============================================================

def request(
    client,
    name,
    method,
    path,
    token=None,
    payload=None,
    expected=200,
):
    headers = {}

    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        response = client.request(
            method,
            path,
            headers=headers,
            json=payload,
        )

        try:
            body = response.json()
        except ValueError:
            body = {}

        if response.status_code != expected:
            record(
                name,
                "FAIL",
                f"Expected {expected}, got "
                f"{response.status_code}: "
                f"{str(body)[:250]}",
            )
            return None

        record(name, "PASS")
        return body

    except httpx.RequestError as exc:
        record(name, "FAIL", str(exc))
        return None


# ============================================================
# 用户登录与 JWT 验证
# ============================================================

def login(client, username, role):
    password = os.getenv(
        f"SMOKE_{role.upper()}_PASSWORD"
    )

    if not password:
        password = getpass(
            f"Password for {username}: "
        )

    body = request(
        client,
        f"Login {username}",
        "POST",
        "/api/v1/auth/login",
        payload={
            "username": username,
            "password": password,
        },
    )

    if not body:
        return None

    data = body.get("data") or {}
    token = data.get("token")
    user = data.get("user") or {}

    if not check(
        f"Role {username}",
        bool(token)
        and user.get("role") == role
        and user.get("username") == username,
    ):
        return None

    me = request(
        client,
        f"JWT /me {username}",
        "GET",
        "/api/v1/auth/me",
        token=token,
    )

    if me:
        check(
            f"JWT identity {username}",
            (me.get("data") or {}).get("user_id")
            == user.get("user_id"),
        )

    return token


# ============================================================
# 成果、需求及标签查询
# ============================================================

def run_catalog(client):
    for name, path, id_key, expected_id in [
        (
            "Achievement detail",
            f"/api/v1/achievements/{ACHIEVEMENT_ID}",
            "achievement_id",
            ACHIEVEMENT_ID,
        ),
        (
            "Demand detail",
            f"/api/v1/demands/{DEMAND_ID}",
            "demand_id",
            DEMAND_ID,
        ),
    ]:
        body = request(client, name, "GET", path)

        if not body:
            continue

        data = body.get("data") or {}

        check(
            f"{name} ID",
            data.get(id_key) == expected_id,
        )

        check(
            f"{name} published",
            bool(data.get("publisher_user_id")),
        )

    request(
        client,
        "Achievement tags",
        "GET",
        f"/api/v1/achievements/{ACHIEVEMENT_ID}/tags",
    )

    request(
        client,
        "Demand tags",
        "GET",
        f"/api/v1/demands/{DEMAND_ID}/tags",
    )


# ============================================================
# 分页查询所有匹配记录
# ============================================================

def fetch_all_matches(client, name, path):
    items = []
    page = 1

    while True:
        body = request(
            client,
            f"{name} page {page}",
            "GET",
            f"{path}?page={page}&page_size=100",
        )

        if body is None:
            return None

        data = body.get("data") or {}
        current = data.get("items")
        pagination = data.get("pagination") or {}

        if not isinstance(current, list):
            record(
                f"{name} response structure",
                "FAIL",
                "items must be a list",
            )
            return None

        items.extend(current)

        total_pages = pagination.get("total_pages")

        if not isinstance(total_pages, int):
            record(
                f"{name} pagination",
                "FAIL",
                "Missing total_pages",
            )
            return None

        if page >= total_pages:
            break

        page += 1

    print(f"  {name}: {len(items)} result(s)")
    return items


# ============================================================
# 双向匹配结果与匹配对象一致性
# ============================================================

def run_matching(client):
    achievement_matches = fetch_all_matches(
        client,
        "Achievement matches",
        f"/api/v1/achievements/{ACHIEVEMENT_ID}/matches",
    )

    demand_matches = fetch_all_matches(
        client,
        "Demand matches",
        f"/api/v1/demands/{DEMAND_ID}/matches",
    )

    if achievement_matches is None or demand_matches is None:
        return

    # 只比较指定成果与需求这一对，而非两个列表总数。
    achievement_pair_ids = {
        item["match_id"]
        for item in achievement_matches
        if item.get("demand_id") == DEMAND_ID
        or (
            item.get("demand_summary") or {}
        ).get("demand_id") == DEMAND_ID
    }

    demand_pair_ids = {
        item["match_id"]
        for item in demand_matches
        if item.get("achievement_id") == ACHIEVEMENT_ID
        or (
            item.get("achievement_summary") or {}
        ).get("achievement_id") == ACHIEVEMENT_ID
    }

    expected_match_id = (
        f"match_{DEMAND_ID}_{ACHIEVEMENT_ID}"
    )

    check(
        "Main S-13 demo pair exists on both sides",
        expected_match_id in achievement_pair_ids
        and expected_match_id in demand_pair_ids,
        (
            f"Expected: {expected_match_id}; "
            f"achievement side: {achievement_pair_ids}; "
            f"demand side: {demand_pair_ids}"
        ),
    )

    if not achievement_pair_ids and not demand_pair_ids:
        print(
            "  No matching record between the "
            "specified achievement and demand."
        )

    # 查询需求侧匹配详情，核对实际关联成果。
    for item in demand_matches:
        match_id = item.get("match_id")

        if not match_id:
            record(
                "Demand match ID",
                "FAIL",
                "Missing match_id",
            )
            continue

        body = request(
            client,
            f"Match detail {match_id}",
            "GET",
            f"/api/v1/matches/{match_id}",
        )

        if body:
            data = body.get("data") or {}

            achievement = data.get("achievement_summary") or {}
            demand = data.get("demand_summary") or {}

            check(
                f"Match {match_id} belongs to demand",
                demand.get("demand_id") == DEMAND_ID,
            )

            check(
                f"Match {match_id} achievement reference",
                bool(achievement.get("achievement_id")),
            )

            print(
                "  Matched achievement:",
                achievement.get("achievement_id"),
            )


# ============================================================
# 查询双方合作意向
# ============================================================

def fetch_all_intents(client, role, token):
    items = []
    page = 1

    while True:
        path = (
            "/api/v1/intents"
            f"?achievement_id={ACHIEVEMENT_ID}"
            f"&demand_id={DEMAND_ID}"
            f"&page={page}&page_size=100"
        )

        body = request(
            client,
            f"{role} intents page {page}",
            "GET",
            path,
            token=token,
        )

        if body is None:
            return None

        data = body.get("data") or {}
        current = data.get("items")
        pagination = data.get("pagination") or {}

        if not isinstance(current, list):
            record(
                f"{role} intents structure",
                "FAIL",
            )
            return None

        items.extend(current)

        total_pages = pagination.get("total_pages")

        if not isinstance(total_pages, int):
            record(
                f"{role} intents pagination",
                "FAIL",
            )
            return None

        if page >= total_pages:
            return items

        page += 1


# ============================================================
# 合作意向状态与模拟联系人访问
# ============================================================

def run_intents(client, tokens):
    researcher = fetch_all_intents(
        client,
        "researcher",
        tokens["researcher"],
    )

    enterprise = fetch_all_intents(
        client,
        "enterprise",
        tokens["enterprise"],
    )

    if researcher is None or enterprise is None:
        return

    r_by_id = {
        item["intent_id"]: item
        for item in researcher
    }

    e_by_id = {
        item["intent_id"]: item
        for item in enterprise
    }

    if not r_by_id or not e_by_id:
        record(
            "Main S-13 collaboration intent",
            "FAIL",
            "Expected an existing collaboration intent",
        )
        return

    # 报告中的联系方式检查以“已确认且已披露”为前提。
    # 若只有 expressed 意向，contact 接口返回 403 也会被当作
    # 预期结果，脚本会在未验证联系方式的情况下误报通过。
    confirmed_ids = {
        intent_id
        for intent_id in set(r_by_id) & set(e_by_id)
        if r_by_id[intent_id].get("status") == "confirmed"
        and r_by_id[intent_id].get("contact_revealed") is True
        and e_by_id[intent_id].get("status") == "confirmed"
        and e_by_id[intent_id].get("contact_revealed") is True
    }

    if not confirmed_ids:
        record(
            "Main S-13 confirmed collaboration intent",
            "FAIL",
            "Expected a confirmed intent with "
            "contact_revealed=true on both sides",
        )
        return

    check(
        "Both parties see same intent IDs",
        set(r_by_id) == set(e_by_id),
        f"Researcher: {list(r_by_id)}, "
        f"Enterprise: {list(e_by_id)}",
    )

    for intent_id in sorted(set(r_by_id) & set(e_by_id)):
        r = r_by_id[intent_id]
        e = e_by_id[intent_id]

        check(
            f"Intent state consistency {intent_id}",
            r.get("status") == e.get("status")
            and r.get("contact_revealed")
            == e.get("contact_revealed"),
        )

        confirmed = (
            r.get("status") == "confirmed"
            and r.get("contact_revealed") is True
        )

        for role, token in tokens.items():
            body = request(
                client,
                f"{role} contact access {intent_id}",
                "GET",
                f"/api/v1/intents/{intent_id}/contact",
                token=token,
                expected=200 if confirmed else 403,
            )

            if confirmed and body:
                data = body.get("data") or {}

                researcher_contact = (
                    data.get("researcher_contact") or {}
                )
                enterprise_contact = (
                    data.get("enterprise_contact") or {}
                )

                check(
                    f"Simulated contacts {role}",
                    data.get("is_simulated") is True
                    and bool(researcher_contact.get("email"))
                    and bool(enterprise_contact.get("email"))
                    and researcher_contact.get("email")
                    != enterprise_contact.get("email"),
                )


# ============================================================
# 已有 Celery pipeline_run 状态验证（可选）
# ============================================================

def run_pipeline_runs(client, token, run_ids):
    if not run_ids:
        skip(
            "Existing Celery pipeline status",
            "No --run-id supplied",
        )
        return

    for run_id in run_ids:
        body = request(
            client,
            f"Pipeline run {run_id}",
            "GET",
            f"/api/v1/pipeline-runs/{run_id}",
            token=token,
        )

        if not body:
            continue

        data = body.get("data") or {}
        status = data.get("status")

        check(
            f"Pipeline run ID {run_id}",
            data.get("run_id") == run_id,
        )

        check(
            f"Pipeline valid status {run_id}",
            status in {
                "running",
                "success",
                "partial",
                "failed",
            },
        )

        if status in {"success", "partial"}:
            record(
                f"Pipeline completed {run_id}",
                "PASS",
            )
        elif status == "failed":
            record(
                f"Pipeline completed {run_id}",
                "FAIL",
                "Worker recorded failed status",
            )
        else:
            skip(
                f"Pipeline completion {run_id}",
                "Still running",
            )


# ============================================================
# 测试统计
# ============================================================

def print_summary():
    passed = sum(
        status == "PASS" for _, status in RESULTS
    )
    failed = sum(
        status == "FAIL" for _, status in RESULTS
    )
    skipped = sum(
        status == "SKIP" for _, status in RESULTS
    )

    print("\n========== S-11 SMOKE TEST ==========")
    print("Passed: ", passed)
    print("Failed: ", failed)
    print("Skipped:", skipped)
    print("=====================================")

    return 1 if failed else 0


# ============================================================
# 主程序
# ============================================================

def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--base",
        default=BASE,
    )

    parser.add_argument(
        "--run-id",
        action="append",
        default=[],
        help="Existing pipeline run ID",
    )

    args = parser.parse_args()

    with httpx.Client(
        base_url=args.base,
        timeout=30,
    ) as client:
        researcher_token = login(
            client,
            "research_demo",
            "researcher",
        )

        enterprise_token = login(
            client,
            "enterprise_demo",
            "enterprise",
        )

        if researcher_token and enterprise_token:
            tokens = {
                "researcher": researcher_token,
                "enterprise": enterprise_token,
            }

            run_catalog(client)
            run_matching(client)
            run_intents(client, tokens)

            run_pipeline_runs(
                client,
                researcher_token,
                args.run_id,
            )

        else:
            record(
                "Authenticated smoke workflow",
                "FAIL",
                "Both accounts must authenticate",
            )

    return print_summary()


if __name__ == "__main__":
    sys.exit(main())
