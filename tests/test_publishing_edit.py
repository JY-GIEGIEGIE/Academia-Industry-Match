
# ============================================================
# S-19 成果与需求编辑接口测试
#
# 功能说明：
# 1. 检查角色权限
# 2. 拒绝非法字段
# 3. 验证请求参数
# 4. 验证编辑、所有权、事务、旧匹配失效及任务投递
# ============================================================

import pytest
import hashlib
import json
from unittest.mock import MagicMock, patch

from sqlalchemy.exc import IntegrityError
from tests.conftest import OTHER_RESEARCHER, RESEARCHER, ENTERPRISE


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


# ---------------------------------------------------------------------------
# S-19 编辑功能：数据库/Celery Mock，不访问真实 PostgreSQL 或 Redis
# ---------------------------------------------------------------------------

CASES = (
    pytest.param(
        "achievement", "/api/v1/achievements/ach_test",
        "achievement_id", "ach_test", RESEARCHER,
        {"title_original": "Updated battery achievement"},
        id="achievement",
    ),
    pytest.param(
        "demand", "/api/v1/demands/dem_test",
        "demand_id", "dem_test", ENTERPRISE,
        {"title": "Updated enterprise demand"},
        id="demand",
    ),
)


def existing_record(kind, user_id):
    """The SELECT ... FOR UPDATE row required by the edit handler."""
    if kind == "achievement":
        return {
            "publisher_user_id": user_id,
            "title_original": "Original achievement",
            "abstract_original": "The original battery abstract has enough detail.",
            "doi": "10.1000/original",
            "source_id": "W123",
        }
    return {
        "publisher_user_id": user_id,
        "title": "Original demand",
        "pain_point": "Insufficient battery energy density",
        "expected_solution": "A safer, high-density battery material",
        "required_trl": 4,
    }


def sql_calls(db):
    return [
        (str(c.args[0]), c.args[1] if len(c.args) > 1 else {})
        for c in db.execute.call_args_list
    ]


def find_sql(db, fragment):
    return [
        (statement, params)
        for statement, params in sql_calls(db)
        if fragment in statement
    ]


@pytest.fixture
def edit_dispatch(db):
    """Patch the dispatcher and track whether it ran before or after commit."""
    timeline = []
    original_commit = db.commit

    def commit():
        timeline.append("commit")
        return original_commit.return_value

    db.commit.side_effect = commit
    with patch("backend.routers.publishing.submit_matching_job") as dispatcher:
        dispatcher.side_effect = lambda session, run_id: timeline.append(
            ("dispatch", session, run_id)
        )
        yield dispatcher, timeline


@pytest.mark.parametrize(
    "kind,path,id_field,object_id,user,payload", CASES
)
def test_edit_success_marks_stale_enqueues_and_dispatches(
    client, login_as, db, edit_dispatch,
    kind, path, id_field, object_id, user, payload,
):
    login_as(user)
    db.execute.return_value.mappings.return_value.first.return_value = (
        existing_record(kind, user["user_id"])
    )
    dispatcher, timeline = edit_dispatch

    response = client.put(path, json=payload)

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data[id_field] == object_id
    assert data["run_id"].startswith("run_")
    db.commit.assert_called_once()
    db.rollback.assert_not_called()
    dispatcher.assert_called_once_with(db, data["run_id"])
    assert timeline[0] == "commit"
    assert timeline[1] == ("dispatch", db, data["run_id"])

    rows = find_sql(db, f"UPDATE {kind}\n")
    assert len(rows) == 1
    assert rows[0][1][id_field] == object_id

    stale = find_sql(db, "UPDATE match_score")
    assert len(stale) == 1
    assert "is_stale = true" in stale[0][0]
    assert f"WHERE {id_field} = :object_id" in stale[0][0]
    assert stale[0][1] == {"object_id": object_id}

    jobs = find_sql(db, "INSERT INTO match_dispatch")
    assert len(jobs) == 1
    assert jobs[0][1] == {
        "run_id": data["run_id"],
        "object_type": kind,
        "object_id": object_id,
        "user_id": user["user_id"],
    }
    assert "'pending'" in jobs[0][0]


@pytest.mark.parametrize(
    "kind,path,id_field,object_id,user,payload", CASES
)
def test_edit_recalculates_hash_using_existing_fields(
    client, login_as, db, edit_dispatch,
    kind, path, id_field, object_id, user, payload,
):
    login_as(user)
    record = existing_record(kind, user["user_id"])
    db.execute.return_value.mappings.return_value.first.return_value = record

    response = client.put(path, json=payload)

    assert response.status_code == 200, response.text
    update_sql, params = find_sql(db, f"UPDATE {kind}\n")[0]
    if kind == "achievement":
        assert params["title"] == payload["title_original"]
        assert params["abstract"] == record["abstract_original"]
        expected = "|".join((
            payload["title_original"],
            record["abstract_original"],
            record["doi"],
            record["source_id"],
        ))
    else:
        assert params["title"] == payload["title"]
        assert params["pain_point"] == record["pain_point"]
        assert params["expected_solution"] == record["expected_solution"]
        assert params["required_trl"] == record["required_trl"]
        expected = "|".join((
            payload["title"],
            record["pain_point"],
            record["expected_solution"],
        ))
    assert params["content_hash"] == hashlib.sha256(
        expected.encode("utf-8")
    ).hexdigest()
    assert "updated_at = now()" in update_sql


@pytest.mark.parametrize(
    "kind,path,id_field,object_id,user,payload", CASES
)
def test_edit_missing_record_returns_404_without_writes(
    client, login_as, db, edit_dispatch,
    kind, path, id_field, object_id, user, payload,
):
    login_as(user)
    db.execute.return_value.mappings.return_value.first.return_value = None
    dispatcher, _ = edit_dispatch

    response = client.put(path, json=payload)

    assert response.status_code == 404
    assert len(sql_calls(db)) == 1  # SELECT ... FOR UPDATE only
    assert "FOR UPDATE" in sql_calls(db)[0][0]
    db.commit.assert_not_called()
    dispatcher.assert_not_called()


@pytest.mark.parametrize(
    "kind,path,id_field,object_id,user,payload", CASES
)
def test_edit_non_owner_returns_403_without_writes(
    client, login_as, db, edit_dispatch,
    kind, path, id_field, object_id, user, payload,
):
    login_as(user)
    db.execute.return_value.mappings.return_value.first.return_value = (
        existing_record(kind, "someone_else")
    )
    dispatcher, _ = edit_dispatch

    response = client.put(path, json=payload)

    assert response.status_code == 403
    assert len(sql_calls(db)) == 1
    db.commit.assert_not_called()
    dispatcher.assert_not_called()


@pytest.mark.parametrize(
    "kind,path,id_field,object_id,user,payload", CASES
)
def test_edit_db_failure_rolls_back_without_dispatch(
    client, login_as, db, edit_dispatch,
    kind, path, id_field, object_id, user, payload,
):
    login_as(user)
    record = existing_record(kind, user["user_id"])
    dispatcher, _ = edit_dispatch

    def execute(query, params=None):
        statement = str(query)
        if "UPDATE match_score" in statement:
            raise IntegrityError(
                statement, params, Exception("simulated DB failure")
            )
        result = MagicMock()
        result.mappings.return_value.first.return_value = record
        return result

    db.execute.side_effect = execute
    response = client.put(path, json=payload)

    assert response.status_code == 409, response.text
    db.rollback.assert_called_once()
    db.commit.assert_not_called()
    dispatcher.assert_not_called()


@pytest.mark.parametrize(
    "kind,path,id_field,object_id,user,payload", CASES
)
def test_edit_commit_failure_rolls_back_without_dispatch(
    client, login_as, db, edit_dispatch,
    kind, path, id_field, object_id, user, payload,
):
    login_as(user)
    db.execute.return_value.mappings.return_value.first.return_value = (
        existing_record(kind, user["user_id"])
    )
    dispatcher, _ = edit_dispatch
    db.commit.side_effect = IntegrityError(
        "COMMIT", {}, Exception("simulated constraint failure")
    )

    response = client.put(path, json=payload)

    assert response.status_code == 409, response.text
    db.rollback.assert_called_once()
    dispatcher.assert_not_called()


@pytest.mark.parametrize(
    "kind,path,id_field,object_id,user,payload", CASES
)
def test_edit_broker_failure_does_not_roll_back_committed_edit(
    client, login_as, db,
    kind, path, id_field, object_id, user, payload,
):
    login_as(user)
    db.execute.return_value.mappings.return_value.first.return_value = (
        existing_record(kind, user["user_id"])
    )
    from fastapi import HTTPException
    with patch(
        "backend.routers.publishing.submit_matching_job",
        side_effect=HTTPException(503, "Matching queue unavailable"),
    ) as dispatcher:
        response = client.put(path, json=payload)

    assert response.status_code == 503
    db.commit.assert_called_once()
    db.rollback.assert_not_called()
    dispatcher.assert_called_once()


@pytest.mark.parametrize(
    "kind,path,id_field,object_id,user,payload", CASES
)
def test_edit_empty_body_rejected(
    client, login_as, db, edit_dispatch,
    kind, path, id_field, object_id, user, payload,
):
    login_as(user)
    dispatcher, _ = edit_dispatch
    response = client.put(path, json={})
    assert response.status_code == 422
    db.execute.assert_not_called()
    db.commit.assert_not_called()
    dispatcher.assert_not_called()


@pytest.mark.parametrize(
    "kind,path,id_field,object_id,user,payload", CASES
)
def test_edit_explicit_null_rejected(
    client, login_as, db, edit_dispatch,
    kind, path, id_field, object_id, user, payload,
):
    login_as(user)
    dispatcher, _ = edit_dispatch
    key = next(iter(payload))
    response = client.put(path, json={key: None})
    assert response.status_code == 422
    db.execute.assert_not_called()
    dispatcher.assert_not_called()


@pytest.mark.parametrize(
    "kind,path,id_field,object_id,user,payload", CASES
)
def test_edit_protected_fields_rejected_without_sql(
    client, login_as, db, edit_dispatch,
    kind, path, id_field, object_id, user, payload,
):
    login_as(user)
    dispatcher, _ = edit_dispatch
    for protected in ("publisher_user_id", "status", "enterprise_id"):
        response = client.put(path, json={protected: "unauthorized"})
        assert response.status_code == 422, (protected, response.text)
    db.execute.assert_not_called()
    dispatcher.assert_not_called()


@pytest.mark.parametrize(
    "kind,path,id_field,object_id,user,payload", CASES
)
def test_edit_primary_tag_updates_in_same_transaction(
    client, login_as, db, edit_dispatch,
    kind, path, id_field, object_id, user, payload,
):
    login_as(user)
    db.execute.return_value.mappings.return_value.first.return_value = (
        existing_record(kind, user["user_id"])
    )
    dispatcher, _ = edit_dispatch

    response = client.put(
        path, json={"primary_tech_field": "electrolyte"}
    )

    assert response.status_code == 200, response.text
    statements = sql_calls(db)
    tag_table = f"{kind}_tag"
    # Preserve the old primary tag and any matching secondary tag.
    assert not find_sql(db, f"DELETE FROM {tag_table}")
    demotions = find_sql(db, f"UPDATE {tag_table}")
    assert len(demotions) == 1
    assert "SET is_primary = false" in demotions[0][0]
    assert demotions[0][1] == {"object_id": object_id}

    insert_tags = find_sql(db, f"INSERT INTO {tag_table}")
    assert len(insert_tags) == 1
    insert_sql, insert_params = insert_tags[0]
    assert "ON CONFLICT" in insert_sql
    assert f"({id_field}, dimension, code) DO UPDATE" in insert_sql
    assert "SET is_primary = true" in insert_sql
    assert "review_status = EXCLUDED.review_status" in insert_sql
    assert insert_params["code"] == "electrolyte"
    assert insert_params["object_id"] == object_id
    assert insert_params["review_status"] == (
        "pending" if kind == "achievement" else "approved"
    )
    # The previous primary must be demoted before the target is promoted.
    assert next(i for i, (sql, _) in enumerate(statements)
                if f"UPDATE {tag_table}" in sql) < next(
                    i for i, (sql, _) in enumerate(statements)
                    if f"INSERT INTO {tag_table}" in sql
                )
    assert "UPDATE match_score" in "\n".join(sql for sql, _ in statements)
    assert "INSERT INTO match_dispatch" in "\n".join(
        sql for sql, _ in statements
    )
    if kind == "demand":
        changes = find_sql(db, "SET tech_fields = CAST")
        assert len(changes) == 1
        assert json.loads(changes[0][1]["tech_fields"]) == ["electrolyte"]
    db.commit.assert_called_once()
    dispatcher.assert_called_once()


@pytest.mark.parametrize(
    "kind,path,id_field,object_id,user,payload", CASES
)
def test_edit_invalid_tag_rejected_before_database(
    client, login_as, db, edit_dispatch,
    kind, path, id_field, object_id, user, payload,
):
    login_as(user)
    dispatcher, _ = edit_dispatch

    response = client.put(
        path, json={"primary_tech_field": "not_a_real_field"}
    )

    assert response.status_code == 422
    db.execute.assert_not_called()
    db.commit.assert_not_called()
    dispatcher.assert_not_called()


def test_demand_edit_valid_trl_is_persisted(enterprise, db, edit_dispatch):
    db.execute.return_value.mappings.return_value.first.return_value = (
        existing_record("demand", ENTERPRISE["user_id"])
    )
    dispatcher, _ = edit_dispatch

    response = enterprise.put(
        "/api/v1/demands/dem_test",
        json={"required_trl": 6},
    )

    assert response.status_code == 200, response.text
    _, params = find_sql(db, "UPDATE demand\n")[0]
    assert params["required_trl"] == 6
    db.commit.assert_called_once()
    dispatcher.assert_called_once()


# -------- S-19 P1: No-op and non-core edits must not requeue --------

@pytest.mark.parametrize(
    "kind,path,id_field,object_id,user,payload", CASES
)
def test_identical_core_edit_is_noop(
    client, login_as, db, edit_dispatch,
    kind, path, id_field, object_id, user, payload,
):
    login_as(user)
    record = existing_record(kind, user["user_id"])
    db.execute.return_value.mappings.return_value.first.return_value = record
    same_value = (
        {"title_original": record["title_original"]} if kind == "achievement"
        else {"title": record["title"]}
    )
    dispatcher, _ = edit_dispatch

    response = client.put(path, json=same_value)

    assert response.status_code == 200, response.text
    assert response.json()["data"] == {id_field: object_id, "run_id": None}
    assert len(sql_calls(db)) == 1  # Only the SELECT ... FOR UPDATE
    assert not find_sql(db, "UPDATE match_score")
    assert not find_sql(db, "INSERT INTO match_dispatch")
    db.commit.assert_not_called()
    db.rollback.assert_called_once()  # Release the row lock
    dispatcher.assert_not_called()


def test_unchanged_achievement_primary_tag_is_noop(
    researcher, db, edit_dispatch
):
    from tests.conftest import RESEARCHER
    record = existing_record("achievement", RESEARCHER["user_id"])

    def execute(query, params=None):
        result = MagicMock()
        if "SELECT code FROM achievement_tag" in str(query):
            result.scalar_one_or_none.return_value = "electrolyte"
        else:
            result.mappings.return_value.first.return_value = record
        return result

    db.execute.side_effect = execute
    dispatcher, _ = edit_dispatch
    response = researcher.put(
        "/api/v1/achievements/ach_test",
        json={"primary_tech_field": "electrolyte"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["run_id"] is None
    assert len(sql_calls(db)) == 2  # Record lock + current primary tag
    assert not find_sql(db, "DELETE FROM achievement_tag")
    assert not find_sql(db, "UPDATE match_score")
    db.commit.assert_not_called()
    dispatcher.assert_not_called()


def test_non_core_demand_edit_saves_without_dispatch(
    enterprise, db, edit_dispatch
):
    from tests.conftest import ENTERPRISE
    record = existing_record("demand", ENTERPRISE["user_id"])
    record["budget_range"] = "100k-200k"
    record["timeline"] = "Q2"
    db.execute.return_value.mappings.return_value.first.return_value = record
    dispatcher, _ = edit_dispatch

    response = enterprise.put(
        "/api/v1/demands/dem_test",
        json={"budget_range": "200k-300k"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["run_id"] is None
    updated = find_sql(db, "UPDATE demand SET budget_range")
    assert len(updated) == 1
    assert updated[0][1]["budget_range"] == "200k-300k"
    assert not find_sql(db, "UPDATE match_score")
    assert not find_sql(db, "INSERT INTO match_dispatch")
    db.commit.assert_called_once()
    dispatcher.assert_not_called()


def test_non_core_same_value_is_noop(enterprise, db, edit_dispatch):
    from tests.conftest import ENTERPRISE
    record = existing_record("demand", ENTERPRISE["user_id"])
    record["budget_range"] = "100k-200k"
    db.execute.return_value.mappings.return_value.first.return_value = record
    dispatcher, _ = edit_dispatch

    response = enterprise.put(
        "/api/v1/demands/dem_test",
        json={"budget_range": "100k-200k"},
    )

    assert response.status_code == 200
    assert response.json()["data"]["run_id"] is None
    assert len(sql_calls(db)) == 1
    db.commit.assert_not_called()
    dispatcher.assert_not_called()


def test_mixed_core_and_non_core_demand_edit_dispatches(
    enterprise, db, edit_dispatch
):
    from tests.conftest import ENTERPRISE
    record = existing_record("demand", ENTERPRISE["user_id"])
    record["budget_range"] = "100k-200k"
    db.execute.return_value.mappings.return_value.first.return_value = record
    dispatcher, _ = edit_dispatch

    response = enterprise.put(
        "/api/v1/demands/dem_test",
        json={"title": "Updated enterprise demand",
              "budget_range": "200k-300k"},
    )

    assert response.status_code == 200, response.text
    run_id = response.json()["data"]["run_id"]
    assert run_id.startswith("run_")
    assert find_sql(db, "UPDATE demand SET budget_range")
    assert len(find_sql(db, "UPDATE match_score")) == 1
    assert len(find_sql(db, "INSERT INTO match_dispatch")) == 1
    db.commit.assert_called_once()
    dispatcher.assert_called_once_with(db, run_id)


# -------- S-19 P1-2: editable fields aligned with /create --------

@pytest.mark.parametrize(
    "payload,expected_sql,expected_params,should_requeue",
    [
        ({"technical_metrics": [{"name": "Energy", "operator": ">=", "value": 10, "unit": "Wh"}]},
         "technical_metrics = CAST(:technical_metrics AS jsonb)", "technical_metrics", True),
        ({"application_scenarios": ["ev_power"]},
         "application_scenarios = CAST(:application_scenarios AS jsonb)", "application_scenarios", True),
        ({"cooperation_modes": ["joint_rd"]},
         "cooperation_modes = CAST(:cooperation_modes AS jsonb)", "cooperation_modes", True),
        ({"region": "other"}, "region = :region", "region", False),
        ({"valid_until": "2027-03-01"}, "valid_until = :valid_until", "valid_until", False),
    ],
)
def test_demand_extended_fields_persist_and_classify(
    enterprise, db, edit_dispatch,
    payload, expected_sql, expected_params, should_requeue,
):
    record = existing_record("demand", ENTERPRISE["user_id"])
    record.update({
        "technical_metrics": [], "application_scenarios": [],
        "cooperation_modes": [], "region": "yangtze_delta",
        "valid_until": "2027-01-01",
    })
    db.execute.return_value.mappings.return_value.first.return_value = record
    dispatcher, _ = edit_dispatch

    response = enterprise.put("/api/v1/demands/dem_test", json=payload)
    assert response.status_code == 200, response.text
    statements = [item for item in sql_calls(db) if expected_sql in item[0]]
    assert len(statements) == 1
    assert expected_params in statements[0][1]
    if expected_params in {"technical_metrics", "application_scenarios", "cooperation_modes"}:
        assert json.loads(statements[0][1][expected_params]) == payload[expected_params]
    if should_requeue:
        assert response.json()["data"]["run_id"]
        assert len(find_sql(db, "UPDATE match_score")) == 1
        dispatcher.assert_called_once()
    else:
        assert response.json()["data"]["run_id"] is None
        assert not find_sql(db, "UPDATE match_score")
        dispatcher.assert_not_called()
    db.commit.assert_called_once()


@pytest.mark.parametrize(
    "payload,expected_dimension,should_requeue",
    [
        ({"application_scenarios": ["ev_power"]}, "application_scenario", True),
        ({"cooperation_modes": ["joint_rd"]}, "cooperation_mode", True),
    ],
)
def test_achievement_multi_tags_persist_and_classify(
    researcher, db, edit_dispatch, payload, expected_dimension, should_requeue,
):
    record = existing_record("achievement", RESEARCHER["user_id"])
    dispatcher, _ = edit_dispatch

    def execute(query, params=None):
        result = MagicMock()
        if "SELECT code FROM achievement_tag" in str(query):
            result.scalars.return_value.all.return_value = []
        else:
            result.mappings.return_value.first.return_value = record
        return result
    db.execute.side_effect = execute
    response = researcher.put("/api/v1/achievements/ach_test", json=payload)
    assert response.status_code == 200, response.text
    inserts = find_sql(db, "INSERT INTO achievement_tag")
    assert len(inserts) == 1
    assert inserts[0][1]["dimension"] == expected_dimension
    assert inserts[0][1]["code"] == next(iter(payload.values()))[0]
    assert bool(response.json()["data"]["run_id"]) == should_requeue
    if should_requeue:
        dispatcher.assert_called_once()
    else:
        dispatcher.assert_not_called()
    db.commit.assert_called_once()


@pytest.mark.parametrize("field,value", [
    ("trl", 6),
    ("key_metrics", [{"name": "cycle_life", "value": 3000}]),
])
def test_achievement_extraction_fields_persist_with_provenance(
    researcher, db, edit_dispatch, field, value,
):
    record = existing_record("achievement", RESEARCHER["user_id"])
    dispatcher, _ = edit_dispatch
    def execute(query, params=None):
        result = MagicMock()
        if "FROM achievement_extraction" in str(query):
            result.mappings.return_value.first.return_value = None
        else:
            result.mappings.return_value.first.return_value = record
        return result
    db.execute.side_effect = execute
    response = researcher.put(
        "/api/v1/achievements/ach_test", json={field: value}
    )
    assert response.status_code == 200, response.text
    provenance = find_sql(db, "INSERT INTO pipeline_run")
    extraction = find_sql(db, "INSERT INTO achievement_extraction")
    assert len(provenance) == 1
    assert len(extraction) == 1
    assert "ON CONFLICT (achievement_id) DO UPDATE" in extraction[0][0]
    assert extraction[0][1]["run_id"] == provenance[0][1]["run_id"]
    if field == "trl":
        assert extraction[0][1]["trl"] == value
    else:
        assert json.loads(extraction[0][1]["key_metrics"]) == value
    assert len(find_sql(db, "UPDATE match_score")) == 1
    db.commit.assert_called_once()
    dispatcher.assert_called_once()


def test_achievement_metadata_edit_does_not_dispatch(researcher, db, edit_dispatch):
    record = existing_record("achievement", RESEARCHER["user_id"])
    record["publication_year"] = 2025
    db.execute.return_value.mappings.return_value.first.return_value = record
    dispatcher, _ = edit_dispatch
    response = researcher.put(
        "/api/v1/achievements/ach_test", json={"publication_year": 2026}
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["run_id"] is None
    assert len(find_sql(db, "publication_year = :publication_year")) == 1
    assert not find_sql(db, "UPDATE match_score")
    dispatcher.assert_not_called()


@pytest.mark.parametrize("kind,path,user", [
    ("achievement", "/api/v1/achievements/ach_test", RESEARCHER),
    ("demand", "/api/v1/demands/dem_test", ENTERPRISE),
])
def test_extended_invalid_enum_is_rejected(
    client, login_as, db, edit_dispatch, kind, path, user,
):
    login_as(user)
    dispatcher, _ = edit_dispatch
    response = client.put(path, json={"application_scenarios": ["not_a_code"]})
    assert response.status_code == 422
    db.execute.assert_not_called()
    dispatcher.assert_not_called()


def test_primary_tag_update_keeps_existing_tag_history():
    """SQL must preserve the previous row and an existing secondary target."""
    from backend.routers.publishing import update_primary_tag

    for table, id_column, status in (
        ("achievement_tag", "achievement_id", "pending"),
        ("demand_tag", "demand_id", "approved"),
    ):
        db = MagicMock()
        update_primary_tag(db, table, id_column, "object_test", "electrolyte")
        calls = sql_calls(db)
        assert len(calls) == 2
        assert "UPDATE" in calls[0][0]
        assert "SET is_primary = false" in calls[0][0]
        assert "DELETE" not in calls[0][0]
        assert "ON CONFLICT" in calls[1][0]
        assert "DELETE" not in calls[1][0]
        assert "evidence" not in calls[1][0].split("DO UPDATE")[1]
        assert "model" not in calls[1][0].split("DO UPDATE")[1]
        assert calls[1][1]["review_status"] == status


def test_invalidate_and_enqueue_reuses_shared_dispatch_helper():
    """The stale-match update and insert must use the shared helper."""
    from unittest.mock import MagicMock, patch
    from backend.routers import publishing

    db = MagicMock()
    with patch.object(publishing, "insert_match_dispatch") as insert:
        run_id = publishing.invalidate_and_enqueue(
            db, "achievement", "ach_test", "user_research_demo"
        )

    assert run_id.startswith("run_")
    insert.assert_called_once_with(
        db, run_id, "achievement", "ach_test", "user_research_demo"
    )
    statements = [str(x.args[0]) for x in db.execute.call_args_list]
    assert len(statements) == 1
    assert "UPDATE match_score" in statements[0]


def test_shared_content_hash_matches_creation_normalization():
    import hashlib
    from backend.routers.publishing import content_hash

    assert content_hash(" First ", " Second ", None) == hashlib.sha256(
        b"First|Second|"
    ).hexdigest()


# -------- S-19 metadata consistency: DOI + merged abstract --------

def test_achievement_edit_validates_merged_legacy_abstract(researcher, db, edit_dispatch):
    record = existing_record("achievement", RESEARCHER["user_id"])
    record["abstract_original"] = "short old abstract"
    db.execute.return_value.mappings.return_value.first.return_value = record
    dispatcher, _ = edit_dispatch
    response = researcher.put(
        "/api/v1/achievements/ach_test", json={"publication_year": 2026}
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == 42201
    assert not find_sql(db, "UPDATE achievement")
    assert not find_sql(db, "INSERT INTO match_dispatch")
    dispatcher.assert_not_called()


@pytest.mark.parametrize("doi", ["not-a-doi", "https://doi.org/bad", "", "10.12/too-short"])
def test_achievement_edit_rejects_invalid_doi_before_db(researcher, db, doi):
    response = researcher.put(
        "/api/v1/achievements/ach_test", json={"doi": doi}
    )
    assert response.status_code == 422, response.text
    db.execute.assert_not_called()


def test_achievement_edit_normalizes_doi_in_hash_and_metadata(researcher, db, edit_dispatch):
    record = existing_record("achievement", RESEARCHER["user_id"])
    record["doi"] = "10.1000/original"
    db.execute.return_value.mappings.return_value.first.return_value = record
    dispatcher, _ = edit_dispatch
    response = researcher.put(
        "/api/v1/achievements/ach_test",
        json={"doi": "https://doi.org/10.1000%2Fupdated"},
    )
    assert response.status_code == 200, response.text
    metadata = find_sql(db, "doi = :doi")
    assert len(metadata) == 1
    assert metadata[0][1]["doi"] == "10.1000/updated"
    update = find_sql(db, "UPDATE achievement\n")
    assert len(update) == 1
    assert update[0][1]["content_hash"] == hashlib.sha256(
        (record["title_original"] + "|" + record["abstract_original"] +
         "|10.1000/updated|" + record["source_id"]).encode("utf-8")
    ).hexdigest()
    assert response.json()["data"]["run_id"] is None
    dispatcher.assert_not_called()


def test_achievement_edit_normalized_equivalent_doi_is_noop(researcher, db, edit_dispatch):
    record = existing_record("achievement", RESEARCHER["user_id"])
    db.execute.return_value.mappings.return_value.first.return_value = record
    dispatcher, _ = edit_dispatch
    response = researcher.put(
        "/api/v1/achievements/ach_test",
        json={"doi": "https://doi.org/10.1000/original"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["run_id"] is None
    assert not find_sql(db, "UPDATE achievement")
    assert not find_sql(db, "INSERT INTO match_dispatch")
    dispatcher.assert_not_called()


def test_achievement_edit_openalex_requires_valid_source_id(researcher, db, edit_dispatch):
    record = existing_record("achievement", RESEARCHER["user_id"])
    record["source"] = "user_manual"
    record["source_id"] = "manual_old"
    db.execute.return_value.mappings.return_value.first.return_value = record
    dispatcher, _ = edit_dispatch
    response = researcher.put(
        "/api/v1/achievements/ach_test", json={"source": "openalex"}
    )
    assert response.status_code == 422, response.text
    assert not find_sql(db, "UPDATE achievement")
    dispatcher.assert_not_called()
