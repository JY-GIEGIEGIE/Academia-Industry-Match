# ============================================================
# S-19 合作意向附言（note）接口测试
#
# 功能说明：
# 1. 验证 POST /intents 支持可选 note 字段
# 2. 验证不提供 note 时兼容旧版请求并写入 NULL
# 3. 验证 note 最大允许 300 字符
# 4. 验证超过 300 字符返回 422 / 42201
# 5. 验证不允许提交额外的未定义字段
# 6. 验证创建时通过参数化 SQL 写入 note
# 7. 验证创建响应包含 note 与 closed_at
# 8. 验证列表查询包含 note 与 closed_at
# 9. 所有数据库操作使用 Mock，不连接真实 PostgreSQL
#
# 测试方式：pytest + FastAPI TestClient + MagicMock
# 测试文件：tests/test_intent_note.py
# ============================================================

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from backend.routers import intents
from tests.conftest import RESEARCHER


URL = "/api/v1/intents"
PAYLOAD = {
    "achievement_id": "ach_test",
    "demand_id": "dem_test",
}
NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)


def setup_create(monkeypatch, db):
    """Mock an owned achievement/demand pair and intent lookup."""
    pair = {
        "achievement_id": "ach_test",
        "demand_id": "dem_test",
        "researcher_id": RESEARCHER["user_id"],
        "enterprise_id": "user_enterprise_demo",
        "achievement_title": "Test achievement",
        "demand_title": "Test demand",
    }

    monkeypatch.setattr(
        intents, "get_pair",
        lambda db, achievement_id, demand_id: pair,
    )
    monkeypatch.setattr(
        intents, "latest_match_id",
        lambda db, achievement_id, demand_id: None,
    )

    # The existing duplicate-intent query returns no match.
    db.execute.return_value.scalar_one_or_none.return_value = None

    return pair


def test_create_intent_with_note(researcher, db, monkeypatch):
    pair = setup_create(monkeypatch, db)
    note = "希望进一步讨论合作方案"

    def fake_get_intent(db, intent_id, lock=False):
        return {
            **pair,
            "intent_id": intent_id,
            "initiator_user_id": RESEARCHER["user_id"],
            "status": "expressed",
            "contact_revealed": False,
            "note": note,
            "closed_at": None,
            "created_at": NOW,
            "updated_at": NOW,
        }

    monkeypatch.setattr(intents, "get_intent", fake_get_intent)

    response = researcher.post(
        URL,
        json={**PAYLOAD, "note": note},
    )

    assert response.status_code == 201, response.text
    assert response.json()["data"]["note"] == note
    assert response.json()["data"]["closed_at"] is None

    # Verify the INSERT passes the note as a SQL parameter.
    insert_call = db.execute.call_args_list[1]
    sql = str(insert_call.args[0])
    params = insert_call.args[1]

    assert "INSERT INTO intent" in sql
    assert ":note" in sql
    assert params["note"] == note
    db.commit.assert_called_once()


def test_create_intent_without_note(researcher, db, monkeypatch):
    pair = setup_create(monkeypatch, db)

    monkeypatch.setattr(
        intents,
        "get_intent",
        lambda db, intent_id, lock=False: {
            **pair,
            "intent_id": intent_id,
            "initiator_user_id": RESEARCHER["user_id"],
            "status": "expressed",
            "contact_revealed": False,
            "note": None,
            "closed_at": None,
            "created_at": NOW,
            "updated_at": NOW,
        },
    )

    response = researcher.post(URL, json=PAYLOAD)

    assert response.status_code == 201
    assert response.json()["data"]["note"] is None

    params = db.execute.call_args_list[1].args[1]
    assert params["note"] is None


def test_note_exactly_300_characters(researcher, db, monkeypatch):
    pair = setup_create(monkeypatch, db)
    note = "a" * 300

    monkeypatch.setattr(
        intents,
        "get_intent",
        lambda db, intent_id, lock=False: {
            **pair,
            "intent_id": intent_id,
            "initiator_user_id": RESEARCHER["user_id"],
            "status": "expressed",
            "contact_revealed": False,
            "note": note,
            "closed_at": None,
            "created_at": NOW,
            "updated_at": NOW,
        },
    )

    response = researcher.post(
        URL, json={**PAYLOAD, "note": note}
    )

    assert response.status_code == 201


def test_note_over_300_characters(researcher, db):
    response = researcher.post(
        URL, json={**PAYLOAD, "note": "a" * 301}
    )

    assert response.status_code == 422
    assert response.json()["code"] == 42201
    db.execute.assert_not_called()


def test_note_rejects_unknown_fields(researcher, db):
    response = researcher.post(
        URL,
        json={**PAYLOAD, "note": "Hello", "extra": "invalid"},
    )

    assert response.status_code == 422
    db.execute.assert_not_called()


def test_intent_list_query_includes_new_fields(
    researcher, db, monkeypatch
):
    count_result = MagicMock()
    count_result.scalar_one.return_value = 0

    list_result = MagicMock()
    list_result.mappings.return_value.all.return_value = []

    db.execute.side_effect = [count_result, list_result]

    response = researcher.get(URL)

    assert response.status_code == 200
    assert response.json()["data"]["items"] == []

    sql = str(db.execute.call_args_list[1].args[0])

    assert "i.note" in sql
    assert "i.closed_at" in sql
