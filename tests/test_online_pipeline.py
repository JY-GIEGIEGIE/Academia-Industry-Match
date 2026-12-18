"""在线前置步骤（extracting / embedding）与 _run_match(needs_extraction=True) 的离线测试。"""

from unittest import mock

from backend.services import online_pipeline
from backend.tasks import _run_match


def _conn():
    return mock.MagicMock()


def _cursor(conn):
    return conn.cursor.return_value.__enter__.return_value


# 1. extract_object(achievement)：抽取落库，主 tech_field 跳过、只写次标签
@mock.patch("backend.services.online_pipeline.extract_labels.extract_one")
@mock.patch("backend.services.online_pipeline.extract_labels.build_records")
@mock.patch("backend.services.online_pipeline.DashScopeClient")
def test_extract_achievement_writes_secondary_tags_only(mock_dashscope, mock_build, mock_extract):
    conn = _conn()
    cur = _cursor(conn)
    # _read_achievement 只 fetchone 一次
    cur.fetchone.return_value = ("标题", "摘要", "article", None, 2024, ["kw"], ["topic"])

    mock_extract.return_value = ({}, {}, False, 0, [])
    labeled = {
        "tags": [
            # 主 tech_field（应被跳过，因为 API 已写 method='human' 主标签）
            {"tag_id": "t1", "achievement_id": "ach_1", "dimension": "tech_field",
             "code": "electrolyte", "is_primary": True, "confidence": 0.9, "evidence": "e",
             "method": "llm", "model": "m", "prompt_version": "v0.1",
             "review_status": "pending", "created_at": "now"},
            # 次标签 application_scenario（应写入）
            {"tag_id": "t2", "achievement_id": "ach_1", "dimension": "application_scenario",
             "code": "ev_power", "is_primary": False, "confidence": 0.8, "evidence": "e",
             "method": "llm", "model": "m", "prompt_version": "v0.1",
             "review_status": "pending", "created_at": "now"},
        ],
        "extraction": {
            "extraction_id": "ext_ach_1", "achievement_id": "ach_1", "material_system": "x",
            "key_metrics": [], "process": [], "trl": 3, "trl_confidence": 0.6,
            "trl_evidence": "e", "ip_status": "unknown", "extraction_run_id": "run_1",
            "model": "m", "prompt_version": "v0.1", "raw_output": {},
            "review_status": "pending", "created_at": "now",
        },
    }
    profile = {"text_id": "txt_ach_1", "achievement_id": "ach_1",
               "text_type": "capability_profile_zh", "language": "zh", "text": "画像",
               "method": "llm", "model": "m", "prompt_version": "v0.1",
               "text_hash": "hash", "created_at": "now"}
    mock_build.return_value = (labeled, profile, False)

    text, text_type = online_pipeline.extract_object(conn, "achievement", "ach_1", "v0.1.2", "run_1")

    assert (text, text_type) == ("画像", "capability_profile")

    # 只写了一个次标签（application_scenario），主 tech_field 被跳过
    tag_execs = [c for c in cur.execute.call_args_list if "INSERT INTO achievement_tag" in c[0][0]]
    assert len(tag_execs) == 1
    params = tag_execs[0][0][1]  # (tag_id, achievement_id, dimension, code, ...)
    assert params[2] == "application_scenario"
    assert params[3] == "ev_power"

    assert any("INSERT INTO achievement_extraction" in c[0][0] for c in cur.execute.call_args_list)
    assert any("INSERT INTO achievement_text" in c[0][0] for c in cur.execute.call_args_list)


# 2. embed_object：调用 embed_texts 并写入 embedding
@mock.patch("backend.services.online_pipeline.DashScopeClient")
def test_embed_object_writes_vector(mock_dashscope):
    conn = _conn()
    cur = _cursor(conn)
    mock_client = mock_dashscope.return_value
    mock_client.embed_texts.return_value = [[0.1, 0.2]]

    online_pipeline.embed_object(conn, "achievement", "ach_1", "画像", "capability_profile", "v0.1.2")

    mock_client.embed_texts.assert_called_once_with(["画像"], text_type="document")
    assert any("INSERT INTO embedding" in c[0][0] for c in cur.execute.call_args_list)


# 3. _run_match(needs_extraction=True)：先 extracting/embedding，再 matching_b2→…→done
def test_run_match_with_needs_extraction_runs_presteps():
    with (
        mock.patch("backend.tasks._set_status") as set_status,
        mock.patch("backend.tasks._connect"),
        mock.patch("backend.tasks.online_pipeline.extract_object", return_value=("画像", "capability_profile")) as extract,
        mock.patch("backend.tasks.online_pipeline.embed_object") as embed,
        mock.patch("backend.tasks.match_loader.load_matching_inputs", return_value={}) as load,
        mock.patch("backend.tasks._compute_b2_matches", return_value=[]),
        mock.patch("backend.tasks._existing_match_ids", return_value=set()),
    ):
        result = _run_match("achievement", "ach_1", "run_1", "v0.1.2", None, True)

    assert result["status"] == "success"
    extract.assert_called_once()
    embed.assert_called_once()
    load.assert_called_once()

    steps = [c.kwargs["config"]["step"] for c in set_status.call_args_list]
    assert steps == ["extracting", "embedding", "matching_b2", "matching_p1", "done"]


# 4. 存量绑定（needs_extraction=False）不跑前置步骤，直接从 matching_b2 开始
def test_run_match_without_extraction_skips_presteps():
    with (
        mock.patch("backend.tasks._set_status") as set_status,
        mock.patch("backend.tasks._connect"),
        mock.patch("backend.tasks.online_pipeline.extract_object") as extract,
        mock.patch("backend.tasks.online_pipeline.embed_object") as embed,
        mock.patch("backend.tasks.match_loader.load_matching_inputs", return_value={}),
        mock.patch("backend.tasks._compute_b2_matches", return_value=[]),
        mock.patch("backend.tasks._existing_match_ids", return_value=set()),
    ):
        _run_match("demand", "dem_1", "run_2", "v0.1.2", None, False)

    extract.assert_not_called()
    embed.assert_not_called()
    steps = [c.kwargs["config"]["step"] for c in set_status.call_args_list]
    assert steps[0] == "matching_b2"
