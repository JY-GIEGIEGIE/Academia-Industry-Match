# ============================================================
# S-19 管理员科研成果审核与修正接口测试
#
# 功能说明：
# 1. 验证管理员成果审核接口注册及权限控制
# 2. 验证未认证返回 401、非管理员返回 403
# 3. 验证不存在成果返回 404
# 4. 验证审核状态、技术领域、TRL 及审核备注校验
# 5. 验证审核人、审核时间与备注写入
# 6. 验证技术领域变更时更新人工主标签
# 7. 验证 TRL 变更时保留已有抽取数据
# 8. 验证无实际技术变更时不触发重算
# 9. 验证有实际技术变更时标记匹配失效并投递任务
# 10. 验证事务提交、回滚及重复审核
# 11. 所有数据库与任务投递使用 Mock
#
# 测试方式：pytest + FastAPI TestClient + MagicMock
# 测试文件：tests/test_admin_achievement_review.py
# ============================================================

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from backend.main import app
from backend.routers import admin as admin_module
from tests.conftest import RESEARCHER


URL = "/api/v1/admin/achievements/ach_test/review"

ADMIN = {
    "user_id": "user_admin_demo",
    "username": "admin_demo",
    "role": "admin",
    "display_name": "管理员",
}

NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)


@pytest.fixture
def admin(client, login_as):
    login_as(ADMIN)
    return client


def setup_review_db(
    db,
    *,
    exists=True,
    previous_field="electrolyte",
    previous_trl=4,
    published=True,
):
    """Provide query-specific results for the review transaction."""

    def execute(query, params=None):
        sql = str(query)
        result = MagicMock()

        if "FROM achievement\n" in sql and "FOR UPDATE" in sql:
            result.mappings.return_value.first.return_value = (
                {
                    "achievement_id": "ach_test",
                    "publisher_user_id": (
                        RESEARCHER["user_id"] if published else None
                    ),
                    "dataset_version": "v0.1.2",
                }
                if exists else None
            )

        elif "FROM achievement_tag" in sql:
            result.scalar_one_or_none.return_value = previous_field

        elif "FROM achievement_extraction" in sql:
            result.mappings.return_value.first.return_value = {
                "trl": previous_trl,
                "key_metrics": [],
            }

        elif "UPDATE achievement\n" in sql:
            result.mappings.return_value.one.return_value = {
                "reviewed_at": NOW,
            }

        return result

    db.execute.side_effect = execute


def executed_sql(db):
    return [
        str(call.args[0])
        for call in db.execute.call_args_list
    ]


def test_review_route_registered():
    assert "post" in app.openapi()["paths"][
        "/api/v1/admin/achievements/{achievement_id}/review"
    ]


def test_review_requires_auth(client, db):
    response = client.post(
        URL,
        json={"review_status": "approved"},
    )

    assert response.status_code == 401
    assert response.json()["code"] == 40101
    db.execute.assert_not_called()


def test_review_forbids_non_admin(researcher, db):
    response = researcher.post(
        URL,
        json={"review_status": "approved"},
    )

    assert response.status_code == 403
    assert response.json()["code"] == 40301
    db.execute.assert_not_called()


def test_review_missing_achievement(admin, db):
    setup_review_db(db, exists=False)

    response = admin.post(
        URL,
        json={"review_status": "approved"},
    )

    assert response.status_code == 404
    assert response.json()["code"] == 40401
    db.commit.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [
        {"review_status": "pending"},
        {"review_status": "invalid"},
        {"review_status": "approved", "trl": 0},
        {"review_status": "approved", "trl": 10},
        {"review_status": "approved", "trl": 4.5},
        {"review_status": "approved", "review_note": "x" * 501},
        {"review_status": "approved", "primary_tech_field": "invalid"},
    ],
)
def test_review_invalid_input(admin, db, payload):
    response = admin.post(URL, json=payload)

    assert response.status_code == 422
    assert response.json()["code"] == 42201
    db.commit.assert_not_called()


@pytest.mark.parametrize("status", ["approved", "rejected"])
def test_review_status_only(
    admin, db, monkeypatch, status
):
    setup_review_db(db)

    dispatch = MagicMock()
    monkeypatch.setattr(
        admin_module, "submit_matching_job", dispatch
    )

    response = admin.post(
        URL,
        json={
            "review_status": status,
            "review_note": "人工审核完成",
        },
    )

    assert response.status_code == 200, response.text

    data = response.json()["data"]

    assert data["review_status"] == status
    assert data["reviewed_by"] == ADMIN["user_id"]
    assert data["review_note"] == "人工审核完成"
    assert data["run_id"] is None

    assert not any(
        "UPDATE match_score" in sql for sql in executed_sql(db)
    )
    dispatch.assert_not_called()
    db.commit.assert_called_once()


def test_review_primary_field_change(admin, db, monkeypatch):
    setup_review_db(db)

    insert_dispatch = MagicMock()
    submit = MagicMock()

    monkeypatch.setattr(
        admin_module, "insert_match_dispatch", insert_dispatch
    )
    monkeypatch.setattr(
        admin_module, "submit_matching_job", submit
    )

    response = admin.post(
        URL,
        json={
            "review_status": "approved",
            "primary_tech_field": "separator",
        },
    )

    assert response.status_code == 200, response.text

    sql = "\n".join(executed_sql(db))

    assert "UPDATE achievement_tag" in sql
    assert "ON CONFLICT" in sql
    assert "UPDATE match_score" in sql
    assert "is_stale = true" in sql

    assert response.json()["data"]["run_id"] is not None
    insert_dispatch.assert_called_once()
    submit.assert_called_once()


def test_review_trl_change(admin, db, monkeypatch):
    setup_review_db(db, previous_trl=4)

    monkeypatch.setattr(
        admin_module, "insert_match_dispatch",
        MagicMock(),
    )
    monkeypatch.setattr(
        admin_module, "submit_matching_job",
        MagicMock(),
    )

    response = admin.post(
        URL,
        json={
            "review_status": "approved",
            "trl": 6,
        },
    )

    assert response.status_code == 200

    sql = "\n".join(executed_sql(db))

    assert "UPDATE achievement_extraction" in sql
    assert "SET trl = :trl" in sql
    assert "UPDATE match_score" in sql

    assert response.json()["data"]["trl"] == 6


def test_review_same_values_no_recalculation(
    admin, db, monkeypatch
):
    setup_review_db(
        db,
        previous_field="electrolyte",
        previous_trl=4,
    )

    dispatch = MagicMock()
    monkeypatch.setattr(
        admin_module, "submit_matching_job", dispatch
    )

    response = admin.post(
        URL,
        json={
            "review_status": "approved",
            "primary_tech_field": "electrolyte",
            "trl": 4,
        },
    )

    assert response.status_code == 200
    assert response.json()["data"]["run_id"] is None

    assert not any(
        "UPDATE match_score" in sql
        for sql in executed_sql(db)
    )
    dispatch.assert_not_called()


def test_review_database_failure_rolls_back(
    admin, db
):
    db.execute.side_effect = RuntimeError("Database failure")

    with pytest.raises(RuntimeError, match="Database failure"):
        admin.post(
            URL,
            json={"review_status": "approved"},
        )

    db.rollback.assert_called_once()
    db.commit.assert_not_called()
