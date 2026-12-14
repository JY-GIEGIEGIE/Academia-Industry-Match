"""成果导入预填：DOI 单条拉取 + PDF 文本/LLM 解析（S-19 / 契约 §3.2）。

两个入口都只返回**预填草案**，不写数据库：
  - `fetch_openalex_by_doi(doi)`：凭 DOI 从 OpenAlex 拉取元数据，严格过滤作者与机构，
    仅返回 source_id / 标题 / 英文摘要 / 年份 / DOI 链接 / 类型 / 语言。
  - `extract_pdf_draft(pdf_bytes)`：pymupdf 提取前 3 页文本，有效字符 < 100 时报错，
    再经 qwen3.8-flash 抽取标题、摘要、建议技术领域、建议 TRL 与关键指标。

错误口径（由 `backend/main.py` 的 HTTP 异常处理器映射为业务码）：
  - 422 → 42201（DOI 格式不合法 / PDF 有效字符不足 / 未能抽取标题摘要）
  - 404 → 40401（OpenAlex 未收录该 DOI）
  - 502 → 50201（OpenAlex 或 LLM 上游超时/异常）

文件大小（≤10 MB → 41301）与 MIME/扩展名（application/pdf/.pdf → 41501）的校验由
调用方（路由层）完成，本模块只处理已通过校验的 PDF 字节流。
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from fastapi import HTTPException

_ROOT = Path(__file__).resolve().parents[2]
_DATA_SCRIPT_DIR = _ROOT / "scripts" / "data"
for _p in (str(_ROOT), str(_DATA_SCRIPT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from config import TECH_FIELDS  # noqa: E402
from scripts.common.llm_client import DashScopeClient  # noqa: E402

logger = logging.getLogger(__name__)

OPENALEX_WORKS = "https://api.openalex.org/works"
OPENALEX_SELECT = "id,doi,title,publication_year,type,language,abstract_inverted_index"
MAX_PDF_CHARS = 8000
RAW_EXCERPT_CHARS = 2000

# OpenAlex type → achievement.type 枚举；未收录的类型归为 other，缺省归 article。
_OPENALEX_TYPE_MAP = {
    "article": "article",
    "review": "review",
    "preprint": "preprint",
    "posted-content": "preprint",
    "patent": "patent",
}

PDF_SYSTEM_PROMPT = """你是科研成果预填助手。根据论文前几页文本，抽取标题、摘要、建议技术领域、建议 TRL 与关键指标。

严格规则：
1. 只能从给定文本抽取，不得编造字段以外的信息。
2. suggested_tech_field 只能从下面技术领域 code 中选择一个，无法判断写 "unknown"：
   {fields}
3. suggested_trl 为 1—9 整数或 null（论文默认 ≤4；无中试/量产证据不得标 7—9）。
4. suggested_metrics 为 [{{"name", "value", "unit"}}]，无可抽指标给空数组。
5. 只输出 JSON，不要 markdown 代码块。

输出 schema：
{{
  "title": "论文标题",
  "abstract": "摘要（可压缩整理，但不编造）",
  "suggested_tech_field": "electrolyte",
  "suggested_trl": 3,
  "suggested_metrics": [{{"name": "离子电导率", "value": "10", "unit": "mS/cm"}}]
}}"""


def _user_agent() -> str:
    mailto = os.getenv("OPENALEX_MAILTO", "").strip()
    if mailto:
        return f"academia-industry-match/0.3 (mailto:{mailto})"
    return "academia-industry-match/0.3"


def _normalize_doi(raw: str) -> str:
    doi = (raw or "").strip()
    doi = re.sub(r"^https?://(dx\.)?doi\.org/", "", doi, flags=re.IGNORECASE)
    doi = re.sub(r"^doi:\s*", "", doi, flags=re.IGNORECASE)
    doi = doi.strip()
    # 与 publishing.py 一致：严格 DOI 格式。
    if not re.fullmatch(r"10\.\d{4,9}/\S+", doi):
        raise HTTPException(status_code=422, detail="DOI 格式不合法")
    return doi


def _reconstruct_abstract(inverted_index) -> str:
    if not isinstance(inverted_index, dict) or not inverted_index:
        return ""
    positions: dict[int, str] = {}
    for word, indexes in inverted_index.items():
        for idx in indexes:
            positions[idx] = word
    return " ".join(positions[i] for i in sorted(positions))


def _map_type(raw) -> str:
    if not raw:
        return "article"
    return _OPENALEX_TYPE_MAP.get(raw, "other")


def _map_language(raw) -> str:
    lang = (raw or "").lower()
    if lang in ("en", "zh", "mixed"):
        return lang
    return "unknown"  # 缺省及未识别统一 unknown，不臆断 en


def fetch_openalex_by_doi(doi: str) -> dict:
    """凭 DOI 从 OpenAlex 拉取单条元数据，返回预填草案（不含作者/机构）。"""
    normalized = _normalize_doi(doi)
    doi_url = "https://doi.org/" + normalized
    url = (
        OPENALEX_WORKS
        + "/"
        + urllib.parse.quote(doi_url, safe="")
        + "?"
        + urllib.parse.urlencode({"select": OPENALEX_SELECT})
    )
    headers = {"User-Agent": _user_agent()}

    try:
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=30) as response:
            work = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise HTTPException(status_code=404, detail=f"OpenAlex 未收录该 DOI：{normalized}")
        logger.exception("OpenAlex DOI 查询失败：%s", normalized)
        raise HTTPException(status_code=502, detail="OpenAlex 上游服务异常，请稍后重试")
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        logger.exception("OpenAlex DOI 查询失败：%s", normalized)
        raise HTTPException(status_code=502, detail="OpenAlex 上游服务异常，请稍后重试")

    abstract = _reconstruct_abstract(work.get("abstract_inverted_index"))
    if not abstract:
        raise HTTPException(
            status_code=422,
            detail="OpenAlex 未提供摘要，无法导入；建议改用 PDF 导入或手动录入",
        )

    return {
        "source": "openalex",
        "source_id": str(work.get("id") or "").rsplit("/", 1)[-1],
        "doi": normalized,
        "source_url": doi_url,
        "title_original": work.get("title") or "",
        "abstract_original": abstract,
        "publication_year": work.get("publication_year"),
        "type": _map_type(work.get("type")),
        "language": _map_language(work.get("language")),
    }


def _extract_pdf_text(pdf_bytes: bytes, max_pages: int = 3) -> str:
    try:
        import fitz  # pymupdf
    except ImportError as exc:
        raise HTTPException(status_code=502, detail="PDF 解析依赖 pymupdf 未安装") from exc
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:  # noqa: BLE001 —— 损坏 PDF 不给前端暴露堆栈
        raise HTTPException(status_code=422, detail="PDF 无法打开，可能损坏或加密") from exc
    try:
        if doc.needs_pass:
            raise HTTPException(
                status_code=422,
                detail="PDF 已加密，无法提取文本；建议改用 DOI 导入或手动录入",
            )
        return "".join(page.get_text() for page in doc[:max_pages])
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 —— 加密/损坏在读取阶段抛错，统一 422
        raise HTTPException(status_code=422, detail="PDF 无法提取文本，可能已加密或损坏") from exc
    finally:
        doc.close()


def _llm_pdf_draft(text: str) -> dict:
    fields = ", ".join(sorted(TECH_FIELDS))
    messages = [
        {"role": "system", "content": PDF_SYSTEM_PROMPT.format(fields=fields)},
        {"role": "user", "content": "论文前几页文本：\n" + text[:MAX_PDF_CHARS]},
    ]
    try:
        client = DashScopeClient()
        result = client.chat_json(messages, max_tokens=2048, temperature=0.0)
    except Exception:  # noqa: BLE001 —— LLM 超时/异常统一归为上游失败
        logger.exception("LLM 预填解析失败")
        raise HTTPException(status_code=502, detail="LLM 预填解析失败，请稍后重试")

    if not isinstance(result, dict):
        raise HTTPException(status_code=502, detail="LLM 预填解析失败，请稍后重试")

    title = str(result.get("title") or "").strip()
    abstract = str(result.get("abstract") or "").strip()
    if not title and not abstract:
        raise HTTPException(status_code=422, detail="PDF 未能抽取出标题或摘要")

    tech_field = result.get("suggested_tech_field")
    tech_field = tech_field if isinstance(tech_field, str) and tech_field in TECH_FIELDS else None

    trl = result.get("suggested_trl")
    trl = trl if isinstance(trl, int) and not isinstance(trl, bool) and 1 <= trl <= 9 else None

    metrics = result.get("suggested_metrics")
    metrics = metrics if isinstance(metrics, list) else []

    return {
        "source": "user_pdf",
        "type": "article",
        "title_original": title,
        "abstract_original": abstract,
        "suggested_tech_field": tech_field,
        "suggested_trl": trl,
        "suggested_metrics": metrics,
        "raw_excerpt": text[:RAW_EXCERPT_CHARS],
    }


def extract_pdf_draft(pdf_bytes: bytes) -> dict:
    """提取 PDF 前 3 页文本并走 LLM 预填；有效字符 < 100 时明确报错。"""
    text = _extract_pdf_text(pdf_bytes)
    valid = re.sub(r"\s+", "", text)
    if len(valid) < 100:
        raise HTTPException(
            status_code=422,
            detail="PDF 有效字符不足 100，可能为扫描件、空文件或损坏文件；建议改用 DOI 导入或手动录入",
        )
    return _llm_pdf_draft(text)
