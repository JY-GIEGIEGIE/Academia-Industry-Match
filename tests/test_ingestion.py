import json

import pytest
from fastapi import HTTPException
from unittest.mock import MagicMock, patch

from backend.services import ingestion


def _fake_fitz(text: str) -> MagicMock:
    """构造假的 pymupdf：fitz.open() 返回一个 Document，doc[:3] 返回一页。"""
    mock_page = MagicMock()
    mock_page.get_text.return_value = text
    mock_doc = MagicMock()
    mock_doc.needs_pass = False  # 非加密 PDF，避免 _extract_pdf_text 提前抛「已加密」
    # doc[:3] 走 __getitem__(slice)，返回一页列表，供 `for page in doc[:3]` 迭代
    mock_doc.__getitem__.return_value = [mock_page]
    fake_fitz = MagicMock()
    fake_fitz.open.return_value = mock_doc
    return fake_fitz


# 1. PDF 有效字符 < 100 → 422
def test_pdf_parser_short_text():
    fake_fitz = _fake_fitz("Too short")  # 9 字符 < 100

    with patch.dict("sys.modules", {"fitz": fake_fitz}):
        with pytest.raises(HTTPException) as excinfo:
            ingestion.extract_pdf_draft(b"fake_bytes")

    assert excinfo.value.status_code == 422
    assert "有效字符不足 100" in excinfo.value.detail


# 2. LLM 上游异常（等价于返回非 JSON）→ 502
def test_pdf_parser_llm_invalid_json():
    fake_fitz = _fake_fitz("A valid text " * 20)  # 260 字符 > 100

    with patch.dict("sys.modules", {"fitz": fake_fitz}), \
         patch("backend.services.ingestion.DashScopeClient") as mock_dashscope:
        mock_dashscope.return_value.chat_json.side_effect = Exception("invalid json")
        with pytest.raises(HTTPException) as excinfo:
            ingestion.extract_pdf_draft(b"fake_bytes")

    assert excinfo.value.status_code == 502
    assert "解析失败" in excinfo.value.detail


# 3. DOI OpenAlex 拉取：还原摘要 + 严格过滤作者/机构
def test_fetch_doi_success():
    payload = {
        "id": "https://openalex.org/W123",
        "doi": "https://doi.org/10.1234/test",
        "title": "Test DOI",
        "publication_year": 2023,
        "type": "article",
        "language": "en",
        "abstract_inverted_index": {"Hello": [0], "World": [1]},
        "authorships": [{"author": {"display_name": "Secret Author"}}],  # 恶意夹带
    }
    mock_resp = MagicMock()
    mock_resp.__enter__.return_value = mock_resp
    mock_resp.__exit__.return_value = False
    mock_resp.read.return_value = json.dumps(payload).encode("utf-8")

    with patch("urllib.request.urlopen", return_value=mock_resp):
        result = ingestion.fetch_openalex_by_doi("10.1234/test")

    assert result["title_original"] == "Test DOI"
    assert result["abstract_original"] == "Hello World"  # 倒排索引被还原
    assert "authorships" not in result  # 严格过滤作者/机构
    assert result["source_id"] == "W123"
    assert result["source_url"] == "https://doi.org/10.1234/test"
