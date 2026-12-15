# ============================================================
# S-19 成果与企业需求公开检索扩展测试
#
# 功能说明：
# 1. 验证成果和需求支持 published 发布状态筛选
# 2. 验证公开成果仅展示 approved/pending 审核状态
# 3. 验证普通检索无法获取 rejected 成果
# 4. 验证成果支持 cooperation_mode 及 review_status 筛选
# 5. 验证需求支持 keyword 及 TRL 区间筛选
# 6. 验证现有合作模式、技术领域筛选保持兼容
# 7. 验证多个筛选条件使用 AND 组合
# 8. 验证无效审核状态返回 422 / 42201
# 9. 验证列表查询使用一致的 COUNT 和 SELECT 条件
# 10. 所有数据库操作使用 Mock，不连接真实 PostgreSQL
#
# 测试方式：pytest + FastAPI TestClient + MagicMock
# 测试文件：tests/test_public_search_filters.py
# ============================================================

import pytest


def setup_empty_results(db):
    from unittest.mock import MagicMock

    count_result = MagicMock()
    count_result.scalar_one.return_value = 0

    list_result = MagicMock()
    list_result.mappings.return_value.all.return_value = []

    db.execute.side_effect = [count_result, list_result]


def query_sql(db):
    return [
        str(call.args[0])
        for call in db.execute.call_args_list
    ]


@pytest.mark.parametrize(
    "endpoint,table",
    [
        ("/api/v1/achievements", "a"),
        ("/api/v1/demands", "d"),
    ],
)
def test_published_filter(client, db, endpoint, table):
    setup_empty_results(db)

    response = client.get(
        endpoint,
        params={"publication_status": "published"},
    )

    assert response.status_code == 200, response.text

    for sql in query_sql(db):
        assert f"{table}.publisher_user_id IS NOT NULL" in sql
        assert f"{table}.published_at IS NOT NULL" in sql


def test_published_achievements_limit_review_status(client, db):
    setup_empty_results(db)

    response = client.get(
        "/api/v1/achievements",
        params={"publication_status": "published"},
    )

    assert response.status_code == 200

    for sql in query_sql(db):
        assert (
            "a.review_status IN ('approved', 'pending')"
            in sql
        )


@pytest.mark.parametrize(
    "publication_status",
    ["all", "unpublished", "published"],
)
def test_public_search_never_exposes_rejected(
    client, db, publication_status
):
    setup_empty_results(db)

    response = client.get(
        "/api/v1/achievements",
        params={
            "publication_status": publication_status,
            "review_status": "rejected",
        },
    )

    assert response.status_code == 200

    for sql in query_sql(db):
        assert (
            "a.review_status <> 'rejected'" in sql
            or "a.review_status IN ('approved', 'pending')" in sql
        )


def test_achievement_cooperation_filter(client, db):
    setup_empty_results(db)

    response = client.get(
        "/api/v1/achievements",
        params={"cooperation_mode": "joint_rd"},
    )

    assert response.status_code == 200

    for sql in query_sql(db):
        assert "coop_filter.dimension = 'cooperation_mode'" in sql
        assert "coop_filter.code = :cooperation_mode" in sql


def test_achievement_combined_filters(client, db):
    setup_empty_results(db)

    response = client.get(
        "/api/v1/achievements",
        params={
            "keyword": "battery",
            "cooperation_mode": "joint_rd",
            "review_status": "approved",
            "trl_min": 3,
        },
    )

    assert response.status_code == 200

    sql = query_sql(db)[1]
    params = db.execute.call_args_list[1].args[1]

    assert " AND " in sql
    assert params["keyword"] == "%battery%"
    assert params["cooperation_mode"] == "joint_rd"
    assert params["review_status"] == "approved"
    assert params["trl_min"] == 3


def test_demand_keyword_and_trl(client, db):
    setup_empty_results(db)

    response = client.get(
        "/api/v1/demands",
        params={
            "keyword": "battery",
            "trl_min": 4,
            "trl_max": 7,
        },
    )

    assert response.status_code == 200

    sql = query_sql(db)[1]
    params = db.execute.call_args_list[1].args[1]

    assert "d.title ILIKE :keyword" in sql
    assert "d.required_trl >= :trl_min" in sql
    assert "d.required_trl <= :trl_max" in sql

    assert params["keyword"] == "%battery%"
    assert params["trl_min"] == 4
    assert params["trl_max"] == 7


def test_demand_existing_cooperation_filter(client, db):
    setup_empty_results(db)

    response = client.get(
        "/api/v1/demands",
        params={"cooperation_mode": "joint_rd"},
    )

    assert response.status_code == 200
    assert "d.cooperation_modes" in query_sql(db)[1]


@pytest.mark.parametrize(
    "endpoint",
    ["/api/v1/achievements", "/api/v1/demands"],
)
def test_invalid_trl_range(client, endpoint):
    response = client.get(
        endpoint,
        params={"trl_min": 8, "trl_max": 3},
    )

    assert response.status_code == 400
    assert response.json()["code"] == 40001


def test_invalid_achievement_review_status(client):
    response = client.get(
        "/api/v1/achievements",
        params={"review_status": "invalid"},
    )

    assert response.status_code == 422
    assert response.json()["code"] == 42201
