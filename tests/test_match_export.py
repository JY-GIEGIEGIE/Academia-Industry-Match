# ============================================================
# S-19 匹配评估单 Markdown 导出接口测试
#
# 功能说明：
# 1. 验证 GET /matches/{match_id}/export 路由注册
# 2. 验证默认 Markdown 格式与统一响应结构
# 3. 验证非法导出格式返回 422 / 42201
# 4. 验证不存在的匹配返回 404 / 40401
# 5. 验证综合分数、推荐理由与量化指标对照
# 6. 验证原文证据来源及四维风险评估
# 7. 验证风险缓释建议正确展示
# 8. 验证缺失 risk/evidence/reranker 分数时正常回退
# 9. 验证输出不包含邮箱和联系电话
# 10. 验证无需 JWT，且不执行数据库写入
#
# 测试方式：pytest + FastAPI TestClient + Mock
# 测试文件：tests/test_match_export.py
# ============================================================

from copy import deepcopy
from unittest.mock import MagicMock

import pytest

from backend.main import app
from backend.routers import matches


URL = "/api/v1/matches/match_test/export"


@pytest.fixture
def match_data():
    return {
        "match_id": "match_test",
        "total_score": 85.0,
        "tag_score": 90.0,
        "semantic_score": 80.0,
        "llm_score": 82.0,
        "reranker_score": 88.0,
        "is_stale": False,
        "reason": "技术路线与需求匹配。",
        "achievement_summary": {
            "title_original": "固态电池技术",
        },
        "demand_summary": {
            "title": "高性能电解质需求",
        },
        "evidence": {
            "metric_matches": [{
                "name": "离子电导率",
                "achievement_value": "12",
                "required_value": ">=10",
                "unit": "mS/cm",
                "matched": True,
            }],
            "snippets": [{
                "side": "achievement",
                "field": "abstract_original",
                "text": "实验验证了高离子电导率。",
                "source_ref": "achievement.abstract_original",
            }],
        },
        "risk": {
            "technical": {
                "score": 3,
                "description": "需要中试验证",
            },
            "market": {
                "score": 2,
                "description": "市场应用明确",
            },
            "ip": {
                "score": 3,
                "description": "知识产权状态待核实",
            },
            "collaboration": {
                "score": 2,
                "description": "合作条件较好",
            },
            "overall": {
                "summary": "技术方向匹配",
                "mitigation": ["开展中试验证", "完成 IP 尽调"],
            },
        },
    }


@pytest.fixture
def mock_match(monkeypatch, match_data):
    def fake_get_match(match_id, ranking, db):
        assert match_id == "match_test"
        assert ranking == "default"
        return {"data": deepcopy(match_data)}

    monkeypatch.setattr(matches, "get_match", fake_get_match)


def test_export_route_registered():
    routes = app.openapi()["paths"]
    assert "get" in routes["/api/v1/matches/{match_id}/export"]


def test_export_success(client, mock_match):
    response = client.get(URL)

    assert response.status_code == 200, response.text

    data = response.json()["data"]

    assert data["filename"] == "match_report_match_test.md"
    assert data["content_type"] == "text/markdown; charset=utf-8"

    markdown = data["markdown"]
    assert "# 产学研对接匹配评估单" in markdown
    assert "85.00" in markdown
    assert "技术路线与需求匹配" in markdown
    assert "离子电导率" in markdown
    assert "achievement.abstract_original" in markdown
    assert "知识产权风险" in markdown
    assert "完成 IP 尽调" in markdown


@pytest.mark.parametrize("fmt", ["pdf", "html", "csv"])
def test_export_invalid_format(client, fmt):
    response = client.get(URL, params={"format": fmt})

    assert response.status_code == 422
    assert response.json()["code"] == 42201


def test_export_missing_match(client, monkeypatch):
    from fastapi import HTTPException

    def missing_match(match_id, ranking, db):
        raise HTTPException(status_code=404, detail="Match not found")

    monkeypatch.setattr(matches, "get_match", missing_match)

    response = client.get(URL)

    assert response.status_code == 404
    assert response.json()["code"] == 40401


def test_export_missing_optional_data(
    client, monkeypatch, match_data
):
    data = deepcopy(match_data)
    data["risk"] = None
    data["evidence"] = None
    data["reranker_score"] = None
    data["llm_score"] = None

    monkeypatch.setattr(
        matches,
        "get_match",
        lambda match_id, ranking, db: {"data": data},
    )

    response = client.get(
        URL,
        params={"ranking": "reranker"},
    )

    assert response.status_code == 200

    markdown = response.json()["data"]["markdown"]
    assert "待精排/暂缺" in markdown
    assert "Reranker 分数" in markdown


def test_export_redacts_email_and_phone(
    client, monkeypatch, match_data
):
    data = deepcopy(match_data)
    data["reason"] = (
        "请联系 example@example.com 或 +86 138 1234 5678"
    )

    monkeypatch.setattr(
        matches,
        "get_match",
        lambda match_id, ranking, db: {"data": data},
    )

    response = client.get(URL)
    markdown = response.json()["data"]["markdown"]

    assert response.status_code == 200
    assert "example@example.com" not in markdown
    assert "+86 138 1234 5678" not in markdown


def test_export_public_and_read_only(client, db, mock_match):
    response = client.get(URL)

    assert response.status_code == 200
    db.commit.assert_not_called()
    db.rollback.assert_not_called()

@pytest.mark.parametrize(
    "value, expected",
    [
        ("+86 138 1234 5678", "[已隐藏电话]"),
        ("138-0012-3456", "[已隐藏电话]"),
        ("1,200,000", "1,200,000"),
        ("12345678", "12345678"),
        ("2026-12-17", "2026-12-17"),
    ],
)
def test_export_phone_redaction_preserves_metrics(value, expected):
    assert matches.export_text(value) == expected


def test_export_preserves_numeric_metrics(
    client, monkeypatch, match_data
):
    data = deepcopy(match_data)

    data["evidence"]["metric_matches"][0][
        "achievement_value"
    ] = "1,200,000"

    data["evidence"]["metric_matches"][0][
        "required_value"
    ] = "12345678"

    monkeypatch.setattr(
        matches,
        "get_match",
        lambda match_id, ranking, db: {"data": data},
    )

    response = client.get(URL)

    assert response.status_code == 200

    markdown = response.json()["data"]["markdown"]

    assert "1,200,000" in markdown
    assert "12345678" in markdown
    assert "[已隐藏电话]" not in markdown
