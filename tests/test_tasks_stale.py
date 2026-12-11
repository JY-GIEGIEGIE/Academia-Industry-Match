
# ============================================================
# S-19 旧匹配失效与重新计算测试
#
# 功能说明：
# 1. 非 stale 匹配仍跳过
# 2. stale 匹配允许重新计算
# 3. 更新时保留 match_id
# 4. 只覆盖 stale 记录
# ============================================================

from unittest.mock import MagicMock

from backend.tasks import _existing_match_ids, _insert_match


def test_existing_fresh_matches_are_skipped():
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value = [("match_fresh",)]

    result = _existing_match_ids(
        conn,
        ["match_fresh", "match_stale"],
    )

    assert result == {"match_fresh"}

    sql = cursor.execute.call_args.args[0]
    assert "is_stale = false" in sql


def test_stale_match_is_recomputed():
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value = []

    result = _existing_match_ids(
        conn,
        ["match_stale"],
    )

    assert result == set()


def test_upsert_refreshes_stale_match_only():
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value

    match = {
        "match_id": "match_dem_1_ach_1",
        "achievement_id": "ach_1",
        "demand_id": "dem_1",
        "total_score": 85.0,
        "tag_score": 90.0,
        "semantic_score": 80.0,
        "llm_score": 85.0,
        "reason": "Updated match",
        "risk": [],
        "evidence": [],
        "model": "test",
        "prompt_version": "v1",
        "dataset_version": "v0.1.2",
        "taxonomy_version": "v0.1",
        "embedding_model_version": "test",
    }

    _insert_match(conn, match)

    sql = cursor.execute.call_args.args[0]

    assert "ON CONFLICT (match_id) DO UPDATE" in sql
    assert "WHERE match_score.is_stale = true" in sql
    assert "is_stale = false" in sql
    assert "match_id =" not in sql.split(
        "ON CONFLICT (match_id) DO UPDATE SET"
    )[1]
