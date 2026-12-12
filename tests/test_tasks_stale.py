"""契约 §2.2.3 编辑重算：Worker 对 is_stale=true 的旧匹配应重算（UPSERT）而非跳过。"""

from unittest import mock

from backend.tasks import _existing_match_ids, _insert_match


def _match(**overrides) -> dict:
    m = {
        "match_id": "match_dem_001_ach_001",
        "achievement_id": "ach_001",
        "demand_id": "dem_001",
        "total_score": 80.0,
        "tag_score": 100.0,
        "semantic_score": 80.0,
        "llm_score": None,
        "reason": "技术领域匹配",
        "risk": None,
        "evidence": None,
        "model": "b2",
        "prompt_version": "b2-rule-v1",
        "dataset_version": "v0.1.2",
        "taxonomy_version": "v0.1",
        "embedding_model_version": "qwen3.7-text-embedding-flash-1024-v1",
        "is_stale": False,
    }
    m.update(overrides)
    return m


def test_existing_match_ids_excludes_stale_rows():
    """is_stale=true 的旧匹配不能算「已存在」，必须允许重算。"""
    conn = mock.MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchall.return_value = [("match_dem_001_ach_001",)]

    result = _existing_match_ids(conn, ["match_dem_001_ach_001"])

    assert result == {"match_dem_001_ach_001"}
    sql = cur.execute.call_args[0][0]
    assert "is_stale = false" in sql


def test_insert_match_upserts_and_clears_stale():
    """重复插入走 DO UPDATE 覆盖分数/明细，并置 is_stale=false。"""
    conn = mock.MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value

    _insert_match(conn, _match())

    sql = cur.execute.call_args[0][0]
    assert "ON CONFLICT (match_id) DO UPDATE" in sql
    assert "is_stale = false" in sql
