
# ============================================================
# S-20 成果与需求编辑接口测试
#
# 功能说明：
# 1. 检查角色权限
# 2. 拒绝非法字段
# 3. 验证请求参数
# ============================================================

import pytest


def test_researcher_cannot_edit_demand(researcher):
    response = researcher.put(
        "/api/v1/demands/dem_test",
        json={"title": "New title"},
    )
    assert response.status_code == 403
    assert response.json()["code"] == 40301


def test_enterprise_cannot_edit_achievement(enterprise):
    response = enterprise.put(
        "/api/v1/achievements/ach_test",
        json={"title_original": "New title"},
    )
    assert response.status_code == 403
    assert response.json()["code"] == 40301


@pytest.mark.parametrize(
    "endpoint",
    [
        "/api/v1/achievements/ach_test",
        "/api/v1/demands/dem_test",
    ],
)
def test_edit_requires_authentication(client, endpoint):
    response = client.put(
        endpoint,
        json={"title": "New title"},
    )
    assert response.status_code == 401


def test_achievement_edit_rejects_protected_fields(researcher):
    response = researcher.put(
        "/api/v1/achievements/ach_test",
        json={"publisher_user_id": "someone_else"},
    )
    assert response.status_code == 422


def test_demand_edit_rejects_invalid_trl(enterprise):
    response = enterprise.put(
        "/api/v1/demands/dem_test",
        json={"required_trl": 15},
    )
    assert response.status_code == 422


def test_demand_edit_rejects_invalid_tech_field(enterprise):
    response = enterprise.put(
        "/api/v1/demands/dem_test",
        json={"primary_tech_field": "invalid_field"},
    )
    assert response.status_code == 422
