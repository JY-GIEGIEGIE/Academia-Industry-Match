"""在线前置步骤（extracting / embedding）与 _run_match 自动抽取的离线测试。"""

from unittest import mock

import pytest

from backend.services import online_pipeline
from backend.tasks import _run_match


def _conn():
    return mock.MagicMock()


def _cursor(conn):
    return conn.cursor.return_value.__enter__.return_value


def _extraction():
    return {
        "extraction_id": "ext_ach_1", "achievement_id": "ach_1", "material_system": "x",
        "key_metrics": [], "process": [], "trl": 3, "trl_confidence": 0.6,
        "trl_evidence": "e", "ip_status": "unknown", "extraction_run_id": "run_1",
        "model": "m", "prompt_version": "v0.1", "raw_output": {},
        "review_status": "pending", "created_at": "now",
    }


def _tag(dimension, code, is_primary):
    return {
        "tag_id": f"tag_{dimension}_{code}", "achievement_id": "ach_1",
        "dimension": dimension, "code": code, "is_primary": is_primary,
        "confidence": 0.8, "evidence": "e", "method": "llm", "model": "m",
        "prompt_version": "v0.1", "review_status": "pending", "created_at": "now",
    }


# 1. extract_object(achievement)：主 tech_field 跳过、只写次标签
@mock.patch("backend.services.online_pipeline.extract_labels.extract_one")
@mock.patch("backend.services.online_pipeline.extract_labels.build_records")
@mock.patch("backend.services.online_pipeline.DashScopeClient")
def test_extract_achievement_writes_secondary_tags_only(mock_dashscope, mock_build, mock_extract):
    conn = _conn()
    cur = _cursor(conn)
    cur.fetchone.return_value = ("标题", "摘要", "article", None, 2024, ["kw"], ["topic"])
    cur.fetchall.return_value = []  # 无 human 标签

    mock_extract.return_value = ({}, {}, False, 0, [])
    labeled = {
        "tags": [_tag("tech_field", "electrolyte", True), _tag("application_scenario", "ev_power", False)],
        "extraction": _extraction(),
    }
    profile = {"text_id": "txt_ach_1", "achievement_id": "ach_1",
               "text_type": "capability_profile_zh", "language": "zh", "text": "画像",
               "method": "llm", "model": "m", "prompt_version": "v0.1",
               "text_hash": "hash", "created_at": "now"}
    mock_build.return_value = (labeled, profile, False)

    text, text_type = online_pipeline.extract_object(conn, "achievement", "ach_1", "v0.1.2", "run_1")

    assert (text, text_type) == ("画像", "capability_profile")
    tag_execs = [c for c in cur.execute.call_args_list if "INSERT INTO achievement_tag" in c[0][0]]
    assert len(tag_execs) == 1
    params = tag_execs[0][0][1]  # (tag_id, achievement_id, dimension, code, ...)
    assert params[2] == "application_scenario"
    assert params[3] == "ev_power"
    assert any("INSERT INTO achievement_extraction" in c[0][0] for c in cur.execute.call_args_list)
    assert any("INSERT INTO achievement_text" in c[0][0] for c in cur.execute.call_args_list)


# 2. extract_object：跳过用户手工标签（含主 tech_field），不降级
@mock.patch("backend.services.online_pipeline.extract_labels.extract_one")
@mock.patch("backend.services.online_pipeline.extract_labels.build_records")
@mock.patch("backend.services.online_pipeline.DashScopeClient")
def test_extract_achievement_skips_human_tags(mock_dashscope, mock_build, mock_extract):
    conn = _conn()
    cur = _cursor(conn)
    cur.fetchone.return_value = ("标题", "摘要", "article", None, 2024, ["kw"], ["topic"])
    # 用户手工指定过：主 tech_field=separator、场景=ev_power
    cur.fetchall.return_value = [("tech_field", "separator"), ("application_scenario", "ev_power")]

    mock_extract.return_value = ({}, {}, False, 0, [])
    labeled = {
        "tags": [
            _tag("tech_field", "electrolyte", True),        # LLM 主 tech_field → 跳过
            _tag("tech_field", "separator", False),         # 与用户主方向相同 → 跳过（不降级）
            _tag("application_scenario", "ev_power", False),  # 与用户手工相同 → 跳过
            _tag("application_scenario", "grid_storage", False),  # 应写入
        ],
        "extraction": _extraction(),
    }
    mock_build.return_value = (labeled, None, False)

    online_pipeline.extract_object(conn, "achievement", "ach_1", "v0.1.2", "run_1")

    tag_execs = [c for c in cur.execute.call_args_list if "INSERT INTO achievement_tag" in c[0][0]]
    written = {f"{c[0][1][2]}:{c[0][1][3]}" for c in tag_execs}
    assert written == {"application_scenario:grid_storage"}


# 3. embed_object：按 embedding_id UPSERT 并刷新 text_hash
@mock.patch("backend.services.online_pipeline.DashScopeClient")
def test_embed_object_upserts_by_embedding_id(mock_dashscope):
    conn = _conn()
    cur = _cursor(conn)
    mock_client = mock_dashscope.return_value
    mock_client.embed_texts.return_value = [[0.1, 0.2]]

    online_pipeline.embed_object(conn, "achievement", "ach_1", "画像", "capability_profile", "v0.1.2")

    mock_client.embed_texts.assert_called_once_with(["画像"], text_type="document")
    sqls = [c[0][0] for c in cur.execute.call_args_list]
    insert_sql = next(s for s in sqls if "INSERT INTO embedding" in s)
    assert "ON CONFLICT (embedding_id) DO UPDATE" in insert_sql
    assert "text_hash = EXCLUDED.text_hash" in insert_sql


# 4. _run_match：新对象缺向量 → 自动在线抽取+向量化后继续匹配
def test_run_match_new_object_auto_extracts():
    with (
        mock.patch("backend.tasks._set_status") as set_status,
        mock.patch("backend.tasks._connect"),
        mock.patch("backend.tasks.online_pipeline.extract_object", return_value=("画像", "capability_profile")) as extract,
        mock.patch("backend.tasks.online_pipeline.embed_object") as embed,
        mock.patch("backend.tasks.match_loader.load_matching_inputs",
                   return_value={"ach_primary": {"ach_new": {"code": "electrolyte"}}, "ach_vectors": {}}) as load,
        mock.patch("backend.tasks._compute_b2_matches", return_value=[]),
        mock.patch("backend.tasks._existing_match_ids", return_value=set()),
    ):
        result = _run_match("achievement", "ach_new", "run_1", "v0.1.2", None)

    assert result["status"] == "success"
    assert extract.call_count == 1
    assert embed.call_count == 1
    assert load.call_count == 2  # 初载 + 抽取后重载
    steps = [c.kwargs["config"]["step"] for c in set_status.call_args_list]
    assert steps == ["queued", "extracting", "embedding", "matching_b2", "matching_p1", "done"]


# 5. _run_match：存量对象已有向量 → 跳过前置步骤
def test_run_match_existing_object_skips_extraction():
    with (
        mock.patch("backend.tasks._set_status") as set_status,
        mock.patch("backend.tasks._connect"),
        mock.patch("backend.tasks.online_pipeline.extract_object") as extract,
        mock.patch("backend.tasks.online_pipeline.embed_object") as embed,
        mock.patch("backend.tasks.match_loader.load_matching_inputs",
                   return_value={"demands": [{"demand_id": "dem_1"}], "demand_vectors": {"dem_1": [0.1] * 1024}}),
        mock.patch("backend.tasks._compute_b2_matches", return_value=[]),
        mock.patch("backend.tasks._existing_match_ids", return_value=set()),
    ):
        _run_match("demand", "dem_1", "run_2", "v0.1.2", None)

    extract.assert_not_called()
    embed.assert_not_called()
    steps = [c.kwargs["config"]["step"] for c in set_status.call_args_list]
    assert steps[:2] == ["queued", "matching_b2"]


# 6. _run_match：已有向量但源文本在向量化后被编辑过 → 重跑 extracting/embedding
def test_run_match_edited_object_refreshes_vectors():
    with (
        mock.patch("backend.tasks._set_status") as set_status,
        mock.patch("backend.tasks._connect"),
        mock.patch("backend.tasks._online_refresh_needed", return_value=True),
        mock.patch("backend.tasks.online_pipeline.extract_object", return_value=("画像", "capability_profile")) as extract,
        mock.patch("backend.tasks.online_pipeline.embed_object") as embed,
        mock.patch("backend.tasks.match_loader.load_matching_inputs",
                   return_value={"demands": [{"demand_id": "dem_1"}], "demand_vectors": {"dem_1": [0.1] * 1024}}),
        mock.patch("backend.tasks._compute_b2_matches", return_value=[]),
        mock.patch("backend.tasks._existing_match_ids", return_value=set()),
    ):
        _run_match("demand", "dem_1", "run_3", "v0.1.2", None)

    extract.assert_called_once()
    embed.assert_called_once()
    steps = [c.kwargs["config"]["step"] for c in set_status.call_args_list]
    assert steps == ["queued", "extracting", "embedding", "matching_b2", "matching_p1", "done"]


# 7. _run_match：未知对象不做在线抽取，仍以 MatchObjectNotFound 失败
def test_run_match_unknown_object_skips_online_extraction():
    with (
        mock.patch("backend.tasks._set_status") as set_status,
        mock.patch("backend.tasks._connect"),
        mock.patch("backend.tasks.online_pipeline.extract_object") as extract,
        mock.patch("backend.tasks.match_loader.load_matching_inputs", return_value={}),
        mock.patch("backend.tasks._compute_b2_matches", side_effect=LookupError("missing")),
    ):
        with pytest.raises(LookupError):
            _run_match("demand", "dem_missing", "run_missing", "v0.1.2", None)

    extract.assert_not_called()
    assert any(c.args[1] == "failed" for c in set_status.call_args_list)


# 8. needs_refresh：updated_at 晚于向量 created_at 才需要刷新
def test_needs_refresh_compares_updated_at_with_embedding_time():
    from datetime import datetime, timezone

    conn = _conn()
    cur = _cursor(conn)
    earlier = datetime(2026, 12, 17, tzinfo=timezone.utc)
    later = datetime(2026, 12, 18, tzinfo=timezone.utc)

    cur.fetchone.return_value = (later, earlier)
    assert online_pipeline.needs_refresh(conn, "achievement", "ach_1") is True

    cur.fetchone.return_value = (earlier, later)
    assert online_pipeline.needs_refresh(conn, "achievement", "ach_1") is False

    cur.fetchone.return_value = (later, None)
    assert online_pipeline.needs_refresh(conn, "demand", "dem_1") is False


# 9. _upsert_extraction：人工维护过的 TRL / 关键指标不被 LLM 抽取覆盖（S-21 DEF-03）
def test_upsert_extraction_preserves_human_trl_and_metrics():
    conn = _conn()
    cur = _cursor(conn)

    online_pipeline._upsert_extraction(conn, _extraction())

    sql = next(
        call[0][0] for call in cur.execute.call_args_list
        if "INSERT INTO achievement_extraction" in call[0][0]
    )
    flat = " ".join(sql.split())
    for column in ("trl", "trl_confidence", "trl_evidence", "key_metrics"):
        assert (
            f"{column} = CASE WHEN achievement_extraction.model = 'human' "
            f"THEN achievement_extraction.{column} ELSE EXCLUDED.{column} END"
        ) in flat
    # 人工标记与 prompt_version 一并保留：否则下一次刷新会因 model 变成 LLM 而重新覆盖
    assert (
        "model = CASE WHEN achievement_extraction.model = 'human' "
        "THEN achievement_extraction.model ELSE EXCLUDED.model END"
    ) in flat
    assert (
        "prompt_version = CASE WHEN achievement_extraction.model = 'human' "
        "THEN achievement_extraction.prompt_version ELSE EXCLUDED.prompt_version END"
    ) in flat
