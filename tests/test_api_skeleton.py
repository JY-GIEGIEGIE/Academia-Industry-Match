# ============================================================
# S-19 产品 API 接口与契约回归测试
#
# 功能说明：
# 1. 验证 S-19 新增 API 的路由、HTTP 方法及响应模型
# 2. 检查用户注册参数、联系方式及行业/地区枚举校验
# 3. 验证 JWT 身份认证与 researcher / enterprise 角色权限
# 4. 测试 PDF 文件类型、大小、完整性及文本提取校验
# 5. 检查成果、需求及匹配反馈的字段和枚举约束
# 6. 验证 401 / 403 / 404 / 413 / 415 / 422 / 502 / 503 错误响应
# 7. 检查静态路由优先级，防止被动态 /{id} 路由捕获
# 8. 验证注册、成果/需求创建及匹配反馈提交成功返回 200
# 9. 验证 DOI 不存在返回 404、格式错误返回 422
# 10. 验证 OpenAlex 服务不可用时返回 502
# 11. 验证统一错误响应格式
# 12. 验证 PDF/LLM 返回无效 JSON 时返回 502
# 13. 验证无效技术领域及 TRL 建议归一化为 null
# 14. 验证有效字段正常保留
# 15. 所有外部 API 调用均使用 Mock，不调用真实 DashScope API
# 16. 使用模拟数据库验证反馈提交与可选原因标签处理
#
# 测试方式：pytest + OpenAPI + TestClient（模拟数据库）
# 测试文件：tests/test_api_skeleton.py
# ============================================================

import pytest
import json
import pymupdf

from unittest.mock import patch, call
import urllib.error

from sqlalchemy.exc import IntegrityError

from backend.auth import RegisterRequest
from backend.routers.matches import MatchFeedbackRequest
from backend.main import app


PATHS = {
    "/api/v1/auth/register": "post",
    "/api/v1/achievements/import/doi": "post",
    "/api/v1/achievements/import/pdf": "post",
    "/api/v1/achievements/create": "post",
    "/api/v1/demands/create": "post",
    "/api/v1/matches/{match_id}/feedback": "post",
}


@pytest.mark.parametrize(
    "path,method", PATHS.items()
)
def test_routes_exist(path, method):
    paths = app.openapi()["paths"]
    assert path in paths
    assert method in paths[path]


def test_registration_rejects_blank_name(client):
    response = client.post(
        "/api/v1/auth/register",
        json={
            "username": "researcher001",
            "password": "securepassword123",
            "role": "researcher",
            "display_name": "   ",
            "organization": "University",
            "contact_email": "user@example.com",
        },
    )
    assert response.status_code == 422
    assert response.json()["code"] == 42201


def test_registration_rejects_invalid_email(client):
    response = client.post(
        "/api/v1/auth/register",
        json={
            "username": "researcher001",
            "password": "securepassword123",
            "role": "researcher",
            "display_name": "Test User",
            "organization": "University",
            "contact_email": "not-an-email",
        },
    )
    assert response.status_code == 422


def test_registration_valid_returns_token(client, db):
    db.execute.return_value.first.return_value = None
    response = client.post(
        "/api/v1/auth/register",
        json={
            "username": "researcher001",
            "password": "securepassword123",
            "role": "researcher",
            "display_name": "Test User",
            "organization": "University",
            "contact_email": "user@example.com",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["code"] == 0
    assert response.json()["data"]["user"]["role"] == "researcher"
    assert response.json()["data"]["token"]
    db.commit.assert_called_once()


def test_doi_requires_auth(client):
    response = client.post(
        "/api/v1/achievements/import/doi",
        json={"doi": "10.1021/acsenergylett.1c02428"},
    )
    assert response.status_code == 401


def test_doi_researcher_skeleton(researcher):
    from unittest.mock import patch

    work = {
        "id": "https://openalex.org/W12345",
        "title": "Battery Technology",
        "abstract_inverted_index": {
            "Battery": [0],
            "research": [1],
        },
        "publication_year": 2025,
        "type": "article",
        "language": "en",
    }

    with patch(
        "backend.routers.publishing.fetch_openalex_work",
        return_value=work,
    ):
        response = researcher.post(
            "/api/v1/achievements/import/doi",
            json={"doi": "10.1000/example"},
        )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["source_id"] == "W12345"


def test_doi_enterprise_forbidden(enterprise):
    response = enterprise.post(
        "/api/v1/achievements/import/doi",
        json={"doi": "10.1021/acsenergylett.1c02428"},
    )
    assert response.status_code == 403


def test_pdf_invalid_type(researcher):
    response = researcher.post(
        "/api/v1/achievements/import/pdf",
        files={"file": (
            "test.txt",
            b"Hello",
            "text/plain",
        )},
    )
    assert response.status_code == 415
    assert response.json()["code"] == 41501


def test_pdf_invalid_content(researcher):
    response = researcher.post(
        "/api/v1/achievements/import/pdf",
        files={"file": (
            "test.pdf",
            b"not a real PDF",
            "application/pdf",
        )},
    )
    assert response.status_code == 422
    assert response.json()["code"] == 42201


def test_pdf_too_large(researcher):
    response = researcher.post(
        "/api/v1/achievements/import/pdf",
        files={"file": (
            "large.pdf",
            b"%PDF-1.4\n" + b"x" * (10 * 1024 * 1024),
            "application/pdf",
        )},
    )
    assert response.status_code == 413




@pytest.fixture
def creation_mocks(db):
    """Simulate a linked enterprise and isolate Celery for HTTP creation tests.

    This is deliberately NOT a PostgreSQL integration test. Database inserts
    are checked via emitted SQL; the broker is never contacted.
    """
    db.execute.return_value.mappings.return_value.first.return_value = {
        "enterprise_id": "ent_006",
        "is_demo": True,
    }
    db.execute.return_value.first.return_value = (1,)
    with patch("backend.routers.publishing.submit_matching_job") as submit:
        yield submit


def insert_statements(db):
    return [
        (str(entry.args[0]), entry.args[1] if len(entry.args) > 1 else {})
        for entry in db.execute.call_args_list
        if str(entry.args[0]).lstrip().upper().startswith("INSERT INTO")
    ]


def check_creation_writes(db, *, table, tag_table, object_id, user_id):
    statements = insert_statements(db)
    assert len(statements) == 3, statements
    assert f"INSERT INTO {table}" in statements[0][0]
    assert f"INSERT INTO {tag_table}" in statements[1][0]
    assert "INSERT INTO match_dispatch" in statements[2][0]
    assert statements[0][1][object_id] == statements[1][1][object_id]
    assert statements[1][1]["code"] == "electrolyte"
    assert statements[2][1]["run_id"].startswith("run_")
    assert statements[2][1]["user_id"] == user_id
    db.commit.assert_called_once()
    db.rollback.assert_not_called()


def test_achievement_create_skeleton(researcher, db, creation_mocks):
    response = researcher.post(
        "/api/v1/achievements/create",
        json={
            "title_original": "Battery Technology",
            "abstract_original": "A" * 50,
            "primary_tech_field": "electrolyte",
        },
    )
    assert response.status_code == 200
    assert response.json()["code"] == 0
    assert response.json()["data"]["achievement_id"].startswith("ach_user_")
    assert response.json()["data"]["run_id"].startswith("run_")
    assert response.json()["data"]["dispatch_status"] == "submitted"
    check_creation_writes(db, table="achievement", tag_table="achievement_tag",
                          object_id="achievement_id", user_id="user_research_demo")
    creation_mocks.assert_called_once_with(db, response.json()["data"]["run_id"])


def test_achievement_researcher_only(enterprise):
    response = enterprise.post(
        "/api/v1/achievements/create",
        json={
            "title_original": "Battery Technology",
            "abstract_original": "A" * 50,
            "primary_tech_field": "electrolyte",
        },
    )
    assert response.status_code == 403


def test_demand_create_skeleton(enterprise, db, creation_mocks):
    response = enterprise.post(
        "/api/v1/demands/create",
        json={
            "title": "Battery Storage",
            "pain_point": "Low efficiency",
            "expected_solution": "Better battery system",
            "required_trl": 6,
            "primary_tech_field": "electrolyte",
        },
    )
    assert response.status_code == 200
    assert response.json()["code"] == 0
    assert response.json()["data"]["demand_id"].startswith("dem_user_")
    assert response.json()["data"]["run_id"].startswith("run_")
    assert response.json()["data"]["dispatch_status"] == "submitted"
    check_creation_writes(db, table="demand", tag_table="demand_tag",
                          object_id="demand_id", user_id="user_enterprise_demo")
    creation_mocks.assert_called_once_with(db, response.json()["data"]["run_id"])



def test_feedback_skeleton(researcher, db):
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)

    db.execute.return_value.mappings.return_value.first.return_value = {
        "feedback_id": "fb_test",
        "match_id": "match_test",
        "user_id": "user_research_demo",
        "rating": "useful",
        "reason_tags": ["trl_gap"],
        "comment": None,
        "created_at": now,
        "updated_at": now,
    }

    response = researcher.post(
        "/api/v1/matches/match_test/feedback",
        json={
            "rating": "useful",
            "reason_tags": ["trl_gap"],
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["code"] == 0
    db.commit.assert_called_once()


def test_feedback_duplicate_tags(researcher):
    response = researcher.post(
        "/api/v1/matches/match_test/feedback",
        json={
            "rating": "useful",
            "reason_tags": ["trl_gap", "trl_gap"],
        },
    )
    assert response.status_code == 422



def test_static_creation_routes_have_priority(
    client, login_as, db, creation_mocks
):
    # Test researcher endpoint
    login_as({
        "user_id": "test_researcher",
        "username": "researcher_test",
        "role": "researcher",
        "display_name": "Test Researcher",
    })

    achievement_response = client.post(
        "/api/v1/achievements/create",
        json={
            "title_original": "Battery Technology",
            "abstract_original": "A" * 50,
            "primary_tech_field": "electrolyte",
        },
    )

    assert achievement_response.status_code == 200, achievement_response.text
    assert achievement_response.json()["data"]["achievement_id"].startswith("ach_user_")

    # Switch authentication to enterprise
    login_as({
        "user_id": "test_enterprise",
        "username": "enterprise_test",
        "role": "enterprise",
        "display_name": "Test Enterprise",
    })

    demand_response = client.post(
        "/api/v1/demands/create",
        json={
            "title": "Battery Storage",
            "pain_point": "Low efficiency",
            "expected_solution": "Better battery system",
            "required_trl": 6,
            "primary_tech_field": "electrolyte",
        },
    )

    assert demand_response.status_code == 200, demand_response.text
    assert demand_response.json()["data"]["demand_id"].startswith("dem_user_")
    assert creation_mocks.call_count == 2


# -------- S-19 contract regression coverage --------

REGISTER_VALID = {
    "username": "researcher001",
    "password": "securepassword123",
    "role": "researcher",
    "display_name": "Test Researcher",
    "organization": "University",
    "contact_email": "researcher@example.com",
}

ACHIEVEMENT_VALID = {
    "title_original": "New battery electrolyte",
    "abstract_original": "This work develops solid-state battery electrolytes for safer batteries.",
    "primary_tech_field": "electrolyte",
}

DEMAND_VALID = {
    "title": "Better electrolyte production",
    "pain_point": "Current production is too expensive",
    "expected_solution": "A scalable electrolyte process",
    "primary_tech_field": "electrolyte",
    "required_trl": 5,
}


def assert_api_error(response, http_status):
    """All S-19 errors must use the existing API envelope."""
    assert response.status_code == http_status, response.text
    body = response.json()
    assert body["code"] == http_status * 100 + 1
    assert isinstance(body["message"], str)
    assert body["data"] is None


@pytest.mark.parametrize("field", ["display_name", "organization"])
def test_register_rejects_whitespace_required_fields(client, field):
    assert_api_error(
        client.post("/api/v1/auth/register", json={**REGISTER_VALID, field: "   "}),
        422,
    )


@pytest.mark.parametrize("email,phone", [
    (None, None),
    ("", ""),
    ("   ", "  "),
])
def test_register_requires_contact_method(client, email, phone):
    assert_api_error(client.post(
        "/api/v1/auth/register",
        json={**REGISTER_VALID, "contact_email": email, "contact_phone": phone},
    ), 422)


@pytest.mark.parametrize("phone", ["12345", "1" * 33])
def test_register_rejects_invalid_phone_length(client, phone):
    assert_api_error(client.post(
        "/api/v1/auth/register",
        json={**REGISTER_VALID, "contact_email": None, "contact_phone": phone},
    ), 422)


@pytest.mark.parametrize("field,bad_value", [
    ("industry", "unknown_industry"),
    ("region", "unknown_region"),
    ("role", "admin"),
])
def test_register_rejects_invalid_enum(client, field, bad_value):
    assert_api_error(client.post(
        "/api/v1/auth/register",
        json={**REGISTER_VALID, field: bad_value},
    ), 422)


def test_register_accepts_phone_only(client, db):
    db.execute.return_value.first.return_value = None
    response = client.post(
        "/api/v1/auth/register",
        json={**REGISTER_VALID, "contact_email": "", "contact_phone": "+86 138 1234 5678"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["code"] == 0
    insert_args = [
        call.args[1] for call in db.execute.call_args_list
        if "INSERT INTO app_user" in str(call.args[0])
    ]
    assert len(insert_args) == 1
    assert insert_args[0]["contact_email"] is None
    assert insert_args[0]["contact_phone"] == "+86 138 1234 5678"


def test_registration_normalizes_contact_strings():
    request = RegisterRequest.model_validate({
        **REGISTER_VALID,
        "contact_email": "  researcher@example.com  ",
        "contact_phone": "  ",
    })
    assert request.contact_email == "researcher@example.com"
    assert request.contact_phone is None
    assert request.display_name == "Test Researcher"


@pytest.mark.parametrize("endpoint,role", [
    ("/api/v1/achievements/import/doi", "researcher"),
    ("/api/v1/achievements/import/pdf", "researcher"),
    ("/api/v1/achievements/create", "researcher"),
    ("/api/v1/demands/create", "enterprise"),
    ("/api/v1/matches/match_test/feedback", "authenticated"),
])
def test_s19_protected_routes_require_auth(client, endpoint, role):
    if endpoint.endswith("/pdf"):
        response = client.post(endpoint, files={"file": ("test.pdf", b"%PDF-", "application/pdf")})
    else:
        response = client.post(endpoint, json={})
    assert_api_error(response, 401)


@pytest.mark.parametrize("path,body", [
    ("/api/v1/achievements/import/doi", {"doi": "10.1000/test"}),
    ("/api/v1/achievements/create", ACHIEVEMENT_VALID),
])
def test_researcher_routes_forbid_enterprise(enterprise, path, body):
    assert_api_error(enterprise.post(path, json=body), 403)


def test_pdf_forbids_enterprise(enterprise):
    assert_api_error(enterprise.post(
        "/api/v1/achievements/import/pdf",
        files={"file": ("test.pdf", b"%PDF-", "application/pdf")},
    ), 403)


def test_demand_create_forbids_researcher(researcher):
    assert_api_error(researcher.post(
        "/api/v1/demands/create", json=DEMAND_VALID,
    ), 403)


@pytest.mark.parametrize("type_value", ["not_a_type", "book"])
def test_achievement_create_rejects_invalid_type(researcher, type_value):
    assert_api_error(researcher.post(
        "/api/v1/achievements/create",
        json={**ACHIEVEMENT_VALID, "type": type_value},
    ), 422)


def test_achievement_create_accepts_import_fields(researcher, db, creation_mocks):
    response = researcher.post(
        "/api/v1/achievements/create",
        json={**ACHIEVEMENT_VALID, "source_id": "W12345", "language": "en", "type": "article"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["code"] == 0
    achievement_sql = next(params for sql, params in insert_statements(db)
                           if "INSERT INTO achievement (" in sql)
    assert achievement_sql["source_id"] == "W12345"
    assert achievement_sql["language"] == "en"
    creation_mocks.assert_called_once()


def test_demand_create_rejects_invalid_region(enterprise):
    assert_api_error(enterprise.post(
        "/api/v1/demands/create", json={**DEMAND_VALID, "region": "mars"},
    ), 422)


def test_demand_create_rejects_invalid_trl(enterprise):
    assert_api_error(enterprise.post(
        "/api/v1/demands/create", json={**DEMAND_VALID, "required_trl": 10},
    ), 422)


@pytest.mark.parametrize("rating,tags", [
    ("very_useful", []),
    ("useful", ["invalid_reason"]),
    ("useful", ["trl_gap", "trl_gap"]),
])
def test_feedback_rejects_invalid_rating_or_tags(researcher, rating, tags):
    assert_api_error(researcher.post(
        "/api/v1/matches/match_test/feedback",
        json={"rating": rating, "reason_tags": tags},
    ), 422)


def test_feedback_rejects_overlong_comment(researcher):
    assert_api_error(researcher.post(
        "/api/v1/matches/match_test/feedback",
        json={"rating": "neutral", "comment": "a" * 301},
    ), 422)



def test_feedback_empty_tags_allowed(researcher, db):
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)

    db.execute.return_value.mappings.return_value.first.return_value = {
        "feedback_id": "fb_test",
        "match_id": "match_test",
        "user_id": "user_research_demo",
        "rating": "neutral",
        "reason_tags": [],
        "comment": None,
        "created_at": now,
        "updated_at": now,
    }

    response = researcher.post(
        "/api/v1/matches/match_test/feedback",
        json={
            "rating": "neutral",
            "reason_tags": [],
        },
    )

    assert response.status_code == 200, response.text
    assert json.loads(
        db.execute.call_args.args[1]["reason_tags"]
    ) == []


def test_feedback_schema_rejects_duplicates_directly():
    with pytest.raises(ValueError):
        MatchFeedbackRequest(rating="useful", reason_tags=["trl_gap", "trl_gap"])


def test_s19_response_schema_fields():
    schemas = app.openapi()["components"]["schemas"]
    assert schemas["PDFImportData"]["properties"]["type"]["default"] == "article"
    for key in ("created_at", "updated_at"):
        assert key in schemas["MatchFeedbackData"]["properties"]
        assert key in schemas["MatchFeedbackData"]["required"]
    for key in ("source_id", "language"):
        assert key in schemas["AchievementCreateRequest"]["properties"]
    assert "admin" not in str(schemas["RegisterRequest"]["properties"]["role"])
    assert "admin" in str(schemas["UserResponse"]["properties"]["role"])


def make_pdf(text=None, *, encrypted=False):
    """Generate real PDFs in memory; no sample files or external services needed."""
    document = pymupdf.open()
    page = document.new_page()
    if text:
        page.insert_text((72, 72), text)
    if encrypted:
        payload = document.tobytes(
            encryption=pymupdf.PDF_ENCRYPT_AES_256,
            owner_pw="owner-password",
            user_pw="user-password",
        )
    else:
        payload = document.tobytes()
    document.close()
    return payload


def post_pdf(client, payload, name="research.pdf", mime="application/pdf"):
    return client.post(
        "/api/v1/achievements/import/pdf",
        files={"file": (name, payload, mime)},
    )


@pytest.mark.parametrize("payload", [b"", b"not a PDF", b"%PDF-1.4\ncorrupted data"])
def test_pdf_empty_or_corrupt_returns_422(researcher, payload):
    assert_api_error(post_pdf(researcher, payload), 422)


def test_pdf_encrypted_returns_422(researcher):
    assert_api_error(post_pdf(researcher, make_pdf("Secret content", encrypted=True)), 422)


@pytest.mark.parametrize("text", [None, "short readable document"])
def test_pdf_scanned_or_short_text_returns_422(researcher, text):
    # A page with no extractable text simulates a scanned/image-only PDF.
    assert_api_error(post_pdf(researcher, make_pdf(text)), 422)


def test_pdf_valid_text_returns_metadata(researcher):
    paragraph = (
        "Battery electrolyte materials show measurable "
        "conductivity and cycle stability."
    )
    payload = make_pdf("\n".join([paragraph] * 4))

    fake_metadata = {
        "title_original": "Battery Electrolytes",
        "abstract_original": "Research on battery electrolyte materials.",
        "suggested_tech_field": "electrolyte",
        "suggested_trl": 4,
        "suggested_metrics": [],
    }

    with patch(
        "backend.routers.publishing.extract_pdf_metadata",
        return_value=fake_metadata,
    ):
        response = post_pdf(researcher, payload)

    assert response.status_code == 200, response.text
    assert response.json()["data"]["source"] == "user_pdf"
    assert response.json()["data"]["suggested_trl"] == 4

@pytest.mark.parametrize("filename,mime", [
    ("not_pdf.txt", "application/pdf"),
    ("research.pdf", "text/plain"),
])
def test_pdf_rejects_wrong_filename_or_mime(researcher, filename, mime):
    assert_api_error(post_pdf(researcher, b"%PDF-1.4", filename, mime), 415)


def test_pdf_oversize_returns_413(researcher):
    assert_api_error(post_pdf(
        researcher, b"%PDF-1.4\n" + b"x" * (10 * 1024 * 1024),
    ), 413)


@pytest.mark.parametrize("route,body", [
    ("/api/v1/achievements/create", ACHIEVEMENT_VALID),
    ("/api/v1/demands/create", DEMAND_VALID),
])
def test_creation_commit_precedes_dispatch(client, login_as, db, creation_mocks, route, body):
    login_as({"user_id": "user_enterprise_demo" if "demands" in route else "user_research_demo",
              "username": "test", "role": "enterprise" if "demands" in route else "researcher",
              "display_name": "Test"})
    def ensure_committed(*args, **kwargs):
        assert db.commit.call_count == 1, "Dispatch must occur after transaction commit"
    creation_mocks.side_effect = ensure_committed
    response = client.post(route, json=body)
    assert response.status_code == 200, response.text
    creation_mocks.assert_called_once()


@pytest.mark.parametrize("route,body,role", [
    ("/api/v1/achievements/create", ACHIEVEMENT_VALID, "researcher"),
    ("/api/v1/demands/create", DEMAND_VALID, "enterprise"),
])
def test_creation_rolls_back_if_insert_fails(client, login_as, db, creation_mocks,
                                             route, body, role):
    login_as({"user_id": f"test_{role}", "username": "test", "role": role,
              "display_name": "Test"})
    original_execute = db.execute
    def fail_on_insert(sql, *args, **kwargs):
        if "INSERT INTO" in str(sql):
            raise IntegrityError("INSERT", {}, Exception("duplicate"))
        return original_execute.return_value
    db.execute.side_effect = fail_on_insert
    response = client.post(route, json=body)
    assert response.status_code == 409, response.text
    db.rollback.assert_called_once()
    db.commit.assert_not_called()
    creation_mocks.assert_not_called()


@pytest.mark.parametrize("route,body,role", [
    ("/api/v1/achievements/create", ACHIEVEMENT_VALID, "researcher"),
    ("/api/v1/demands/create", DEMAND_VALID, "enterprise"),
])
def test_creation_rejects_unknown_primary_tech_field(client, login_as, db,
                                                     creation_mocks, route, body, role):
    login_as({"user_id": f"test_{role}", "username": "test", "role": role,
              "display_name": "Test"})
    response = client.post(route, json={**body, "primary_tech_field": "not_in_taxonomy"})
    assert_api_error(response, 422)
    db.commit.assert_not_called()
    creation_mocks.assert_not_called()


def test_demand_create_requires_linked_enterprise(enterprise, db, creation_mocks):
    db.execute.return_value.mappings.return_value.first.return_value = {
        "enterprise_id": None,
        "is_demo": False,
    }
    response = enterprise.post("/api/v1/demands/create", json=DEMAND_VALID)
    assert_api_error(response, 409)
    db.commit.assert_not_called()
    creation_mocks.assert_not_called()


def test_demand_create_uses_legacy_demo_enterprise(enterprise, db, creation_mocks):
    db.execute.return_value.mappings.return_value.first.return_value = {
        "enterprise_id": None,
        "is_demo": True,
    }
    response = enterprise.post("/api/v1/demands/create", json=DEMAND_VALID)
    assert response.status_code == 200, response.text
    params = next(params for sql, params in insert_statements(db)
                  if "INSERT INTO demand (" in sql)
    assert params["enterprise_id"] == "ent_006"


def test_doi_not_found_returns_404(researcher):
    """OpenAlex 返回 404 时，接口应返回 40401。"""

    error = urllib.error.HTTPError(
        url="https://api.openalex.org/works/test",
        code=404,
        msg="Not Found",
        hdrs=None,
        fp=None,
    )

    with patch(
        "backend.routers.publishing.urllib.request.urlopen",
        side_effect=error,
    ):
        response = researcher.post(
            "/api/v1/achievements/import/doi",
            json={"doi": "10.1000/not-found"},
        )

    assert response.status_code == 404
    assert response.json()["code"] == 40401
    assert response.json()["data"] is None


@pytest.mark.parametrize(
    "invalid_doi",
    [
        "",
        "not-a-doi",
        "123456",
        "https://example.com/paper",
        "10.invalid/test",
        "doi:",
    ],
)
def test_doi_invalid_format_returns_422(
    researcher,
    invalid_doi,
):
    """无效 DOI 应在调用 OpenAlex 前被拒绝。"""

    with patch(
        "backend.routers.publishing.fetch_openalex_work"
    ) as mock_fetch:
        response = researcher.post(
            "/api/v1/achievements/import/doi",
            json={"doi": invalid_doi},
        )

    assert response.status_code == 422
    assert response.json()["code"] == 42201
    mock_fetch.assert_not_called()


def test_openalex_network_failure_returns_502(researcher):
    """网络故障时返回 50201，而不是 500。"""

    with patch(
        "backend.routers.publishing.urllib.request.urlopen",
        side_effect=urllib.error.URLError(
            "Connection refused"
        ),
    ):
        response = researcher.post(
            "/api/v1/achievements/import/doi",
            json={"doi": "10.1000/network-error"},
        )

    assert response.status_code == 502
    assert response.json()["code"] == 50201
    assert response.json()["data"] is None


def test_openalex_bad_response_returns_502(researcher):
    """OpenAlex 返回不完整元数据时返回 502。"""

    with patch(
        "backend.routers.publishing.fetch_openalex_work",
        return_value={
            "id": "https://openalex.org/W12345",
            "title": "",
            "abstract_inverted_index": {
                "Battery": [0]
            },
        },
    ):
        response = researcher.post(
            "/api/v1/achievements/import/doi",
            json={"doi": "10.1000/bad-metadata"},
        )

    assert response.status_code == 502
    assert response.json()["code"] == 50201


def test_pdf_llm_invalid_json_returns_502(researcher):
    """LLM 返回无法解析的 JSON 时返回 50201。"""

    paragraph = (
        "Battery electrolyte materials show measurable "
        "conductivity and cycle stability."
    )
    payload = make_pdf("\n".join([paragraph] * 4))

    with patch(
        "backend.routers.publishing.extract_pdf_metadata",
        side_effect=ValueError("Invalid JSON"),
    ):
        response = post_pdf(researcher, payload)

    assert response.status_code == 502
    assert response.json()["code"] == 50201
    assert response.json()["data"] is None


@pytest.mark.parametrize(
    "tech_field,trl,expected_tech,expected_trl",
    [
        ("invalid_field", 5, None, 5),
        ("electrolyte", 15, "electrolyte", None),
        ("electrolyte", -1, "electrolyte", None),
        ("invalid_field", "high", None, None),
        ("electrolyte", 6, "electrolyte", 6),
        (None, None, None, None),
    ],
)
def test_pdf_invalid_suggestions_normalized(
    researcher,
    tech_field,
    trl,
    expected_tech,
    expected_trl,
):
    """LLM 建议字段必须经过 taxonomy 和 TRL 范围校验。"""

    paragraph = (
        "Battery electrolyte materials show measurable "
        "conductivity and cycle stability."
    )
    payload = make_pdf("\n".join([paragraph] * 4))

    mock_metadata = {
        "title_original": "Advanced Battery Electrolytes",
        "abstract_original": (
            "This research investigates battery "
            "electrolyte performance and stability."
        ),
        "suggested_tech_field": tech_field,
        "suggested_trl": trl,
        "suggested_metrics": [],
    }

    with patch(
        "backend.routers.publishing.extract_pdf_metadata",
        return_value=mock_metadata,
    ):
        response = post_pdf(researcher, payload)

    assert response.status_code == 200, response.text

    data = response.json()["data"]
    assert data["suggested_tech_field"] == expected_tech
    assert data["suggested_trl"] == expected_trl
    assert data["source"] == "user_pdf"


# -------- S-19: /achievements/create optional-field persistence --------


def _creation_sql_calls(db):
    return [
        (str(call.args[0]), call.args[1] if len(call.args) > 1 else {})
        for call in db.execute.call_args_list
    ]


def test_achievement_create_persists_optional_tags_and_extraction(
    researcher, db, creation_mocks
):
    payload = {
        **ACHIEVEMENT_VALID,
        "trl": 6,
        "key_metrics": [{"name": "energy_density", "value": 260, "unit": "Wh/kg"}],
        "application_scenarios": ["ev_power"],
        "cooperation_modes": ["joint_rd"],
    }
    response = researcher.post("/api/v1/achievements/create", json=payload)
    assert response.status_code == 200, response.text
    achievement_id = response.json()["data"]["achievement_id"]
    calls = _creation_sql_calls(db)

    tags = [(sql, params) for sql, params in calls
            if "INSERT INTO achievement_tag" in sql]
    assert len(tags) == 3  # primary, application scenario, cooperation mode
    actual_tags = {(params.get("dimension", "tech_field"), params["code"])
                   for _, params in tags}
    assert actual_tags == {
        ("tech_field", "electrolyte"),
        ("application_scenario", "ev_power"),
        ("cooperation_mode", "joint_rd"),
    }
    for _, params in tags:
        assert params["achievement_id"] == achievement_id

    provenance = [(sql, params) for sql, params in calls
                  if "INSERT INTO pipeline_run" in sql]
    extraction = [(sql, params) for sql, params in calls
                  if "INSERT INTO achievement_extraction" in sql]
    assert len(provenance) == 1
    assert len(extraction) == 1
    assert extraction[0][1]["object_id"] == achievement_id
    assert extraction[0][1]["trl"] == 6
    assert json.loads(extraction[0][1]["key_metrics"]) == payload["key_metrics"]
    assert extraction[0][1]["run_id"] == provenance[0][1]["run_id"]
    assert json.loads(provenance[0][1]["config"])["source"] == "manual_create"

    assert "INSERT INTO match_dispatch" in calls[-1][0]
    db.commit.assert_called_once()
    creation_mocks.assert_called_once_with(db, response.json()["data"]["run_id"])


def test_achievement_create_with_trl_only_creates_extraction(
    researcher, db, creation_mocks
):
    response = researcher.post(
        "/api/v1/achievements/create",
        json={**ACHIEVEMENT_VALID, "trl": 4},
    )
    assert response.status_code == 200, response.text
    calls = _creation_sql_calls(db)
    extraction = [params for sql, params in calls
                  if "INSERT INTO achievement_extraction" in sql]
    assert len(extraction) == 1
    assert extraction[0]["trl"] == 4
    assert json.loads(extraction[0]["key_metrics"]) == []


def test_achievement_create_omitted_optional_values_do_not_create_extraction(
    researcher, db, creation_mocks
):
    response = researcher.post(
        "/api/v1/achievements/create", json=ACHIEVEMENT_VALID,
    )
    assert response.status_code == 200, response.text
    calls = _creation_sql_calls(db)
    assert not any("INSERT INTO achievement_extraction" in sql for sql, _ in calls)
    assert not any("INSERT INTO pipeline_run" in sql for sql, _ in calls)


@pytest.mark.parametrize("field,value", [
    ("application_scenarios", ["not_a_scenario"]),
    ("cooperation_modes", ["not_a_mode"]),
    ("application_scenarios", ["ev_power", "ev_power"]),
])
def test_achievement_create_rejects_invalid_optional_tag_values(
    researcher, db, creation_mocks, field, value
):
    response = researcher.post(
        "/api/v1/achievements/create",
        json={**ACHIEVEMENT_VALID, field: value},
    )
    assert response.status_code == 422, response.text
    db.execute.assert_not_called()
    db.commit.assert_not_called()
    creation_mocks.assert_not_called()


def test_achievement_create_optional_field_db_failure_rolls_back(
    researcher, db, creation_mocks
):
    from unittest.mock import MagicMock
    from sqlalchemy.exc import IntegrityError

    def execute(query, params=None):
        if "INSERT INTO achievement_extraction" in str(query):
            raise IntegrityError(str(query), params, Exception("constraint failed"))
        return MagicMock()

    db.execute.side_effect = execute
    response = researcher.post(
        "/api/v1/achievements/create",
        json={**ACHIEVEMENT_VALID, "trl": 7},
    )
    assert response.status_code == 409, response.text
    db.rollback.assert_called_once()
    db.commit.assert_not_called()
    creation_mocks.assert_not_called()


# ---------- S-19: Created record remains accessible if broker is down ----------

@pytest.mark.parametrize("route,body,role,id_field", [
    ("/api/v1/achievements/create", ACHIEVEMENT_VALID, "researcher", "achievement_id"),
    ("/api/v1/demands/create", DEMAND_VALID, "enterprise", "demand_id"),
])
def test_create_broker_unavailable_returns_retryable_with_ids(
    client, login_as, db, creation_mocks, route, body, role, id_field
):
    from fastapi import HTTPException

    login_as({
        "user_id": f"test_{role}",
        "username": "test",
        "role": role,
        "display_name": "Test",
    })
    creation_mocks.side_effect = HTTPException(503, "Broker unavailable")

    response = client.post(route, json=body)

    assert response.status_code == 200, response.text
    result = response.json()["data"]
    assert result[id_field].startswith("ach_user_" if role == "researcher" else "dem_user_")
    assert result["run_id"].startswith("run_")
    assert result["dispatch_status"] == "retryable"
    db.commit.assert_called_once()  # creation transaction is already committed
    db.rollback.assert_not_called()
    creation_mocks.assert_called_once_with(db, result["run_id"])


@pytest.mark.parametrize("route,body,role", [
    ("/api/v1/achievements/create", ACHIEVEMENT_VALID, "researcher"),
    ("/api/v1/demands/create", DEMAND_VALID, "enterprise"),
])
def test_create_dispatch_conflict_is_not_reported_as_retryable(
    client, login_as, db, creation_mocks, route, body, role
):
    from fastapi import HTTPException

    login_as({
        "user_id": f"test_{role}",
        "username": "test",
        "role": role,
        "display_name": "Test",
    })
    creation_mocks.side_effect = HTTPException(409, "Not retryable")
    response = client.post(route, json=body)
    assert response.status_code == 409
    db.commit.assert_called_once()


def test_create_response_contract_includes_dispatch_status():
    schemas = app.openapi()["components"]["schemas"]
    for model in ("AchievementCreateData", "DemandCreateData"):
        status = schemas[model]["properties"]["dispatch_status"]
        # Accept both the inline enum and a referenced Literal definition.
        assert "dispatch_status" in schemas[model]["properties"]
        assert "submitted" in str(status) or "enum" in str(status)


# ---------- S-19 Q2: OpenAlex may have a valid work without an abstract ----------

@pytest.mark.parametrize("abstract_index", [None, {}])
def test_s19_q2_doi_without_abstract_returns_draft(researcher, abstract_index):
    work = {
        "id": "https://openalex.org/W12345",
        "title": "Battery Research Without Abstract",
        "abstract_inverted_index": abstract_index,
        "publication_year": 2025,
        "type": "article",
        "language": "en",
    }
    with patch(
        "backend.routers.publishing.fetch_openalex_work", return_value=work
    ) as fetch:
        response = researcher.post(
            "/api/v1/achievements/import/doi",
            json={"doi": "https://doi.org/10.1000/no-abstract"},
        )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert response.json()["code"] == 0
    assert data["source"] == "openalex"
    assert data["source_id"] == "W12345"
    assert data["doi"] == "10.1000/no-abstract"
    assert data["title_original"] == work["title"]
    assert data["abstract_original"] == ""
    fetch.assert_called_once_with("10.1000/no-abstract")


def test_s19_q2_doi_existing_abstract_is_preserved(researcher):
    work = {
        "id": "https://openalex.org/W55555",
        "title": "Battery Technology",
        "abstract_inverted_index": {"Battery": [0], "research": [1]},
        "type": "article",
    }
    with patch("backend.routers.publishing.fetch_openalex_work", return_value=work):
        response = researcher.post(
            "/api/v1/achievements/import/doi",
            json={"doi": "10.1000/with-abstract"},
        )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["abstract_original"] == "Battery research"


# -------- S-19 create metadata consistency --------

@pytest.mark.parametrize("source_id", [None, "", "manual_bad"])
def test_achievement_create_requires_source_id_for_openalex(researcher, db, creation_mocks, source_id):
    response = researcher.post(
        "/api/v1/achievements/create",
        json={**ACHIEVEMENT_VALID, "source": "openalex", "source_id": source_id,
              "doi": "10.1000/test"},
    )
    assert response.status_code == 422, response.text
    db.execute.assert_not_called()
    creation_mocks.assert_not_called()


@pytest.mark.parametrize("doi", ["not-a-doi", "10.3/short", "https://doi.org/wrong", ""])
def test_achievement_create_rejects_invalid_doi(researcher, db, creation_mocks, doi):
    response = researcher.post(
        "/api/v1/achievements/create", json={**ACHIEVEMENT_VALID, "doi": doi}
    )
    assert response.status_code == 422, response.text
    db.execute.assert_not_called()
    creation_mocks.assert_not_called()


def test_achievement_create_normalizes_doi_and_hash(researcher, db, creation_mocks):
    from backend.routers.publishing import content_hash

    response = researcher.post(
        "/api/v1/achievements/create",
        json={**ACHIEVEMENT_VALID, "source": "openalex", "source_id": "W12345",
              "doi": "https://doi.org/10.1000%2Fexample"},
    )
    assert response.status_code == 200, response.text
    rows = [c.args[1] for c in db.execute.call_args_list
            if "INSERT INTO achievement (" in str(c.args[0])]
    assert len(rows) == 1
    assert rows[0]["source_id"] == "W12345"
    assert rows[0]["doi"] == "10.1000/example"
    assert rows[0]["content_hash"] == content_hash(
        ACHIEVEMENT_VALID["title_original"],
        ACHIEVEMENT_VALID["abstract_original"],
        "10.1000/example", "W12345",
    )
    creation_mocks.assert_called_once()

# -------- S-19 OpenAlex reliability regression tests --------

import io
from unittest.mock import MagicMock


def openalex_http_error(status):
    return urllib.error.HTTPError(
        url="https://api.openalex.org/works/test",
        code=status,
        msg="Upstream error",
        hdrs=None,
        fp=None,
    )


def openalex_success_response():
    response = MagicMock()
    response.__enter__.return_value = io.BytesIO(
        json.dumps({
            "id": "https://openalex.org/W12345",
            "title": "Battery Technology",
            "abstract_inverted_index": {"Battery": [0], "research": [1]},
        }).encode("utf-8")
    )
    return response


@pytest.mark.parametrize("status", [429, 503])
def test_openalex_retries_transient_http_error(status):
    from backend.routers.publishing import fetch_openalex_work

    with (
        patch("backend.routers.publishing.urllib.request.urlopen") as mock_get,
        patch("backend.routers.publishing.time.sleep") as mock_sleep,
    ):
        mock_get.side_effect = [
            openalex_http_error(status),
            openalex_success_response(),
        ]
        work = fetch_openalex_work("10.1000/example")

    assert work["title"] == "Battery Technology"
    assert mock_get.call_count == 2
    mock_sleep.assert_called_once_with(0.25)


@pytest.mark.parametrize("status", [429, 503])
def test_openalex_retry_limit(status):
    from fastapi import HTTPException
    from backend.routers.publishing import fetch_openalex_work

    with (
        patch(
            "backend.routers.publishing.urllib.request.urlopen",
            side_effect=openalex_http_error(status),
        ) as mock_get,
        patch("backend.routers.publishing.time.sleep") as mock_sleep,
    ):
        with pytest.raises(HTTPException) as exc:
            fetch_openalex_work("10.1000/example")

    assert exc.value.status_code == 502
    assert mock_get.call_count == 3
    assert [c.args[0] for c in mock_sleep.call_args_list] == [0.25, 0.5]


@pytest.mark.parametrize("status,expected", [
    (400, 502), (401, 502), (403, 502), (404, 404),
])
def test_openalex_does_not_retry_permanent_http_error(status, expected):
    from fastapi import HTTPException
    from backend.routers.publishing import fetch_openalex_work

    with (
        patch(
            "backend.routers.publishing.urllib.request.urlopen",
            side_effect=openalex_http_error(status),
        ) as mock_get,
        patch("backend.routers.publishing.time.sleep") as mock_sleep,
    ):
        with pytest.raises(HTTPException) as exc:
            fetch_openalex_work("10.1000/example")

    assert exc.value.status_code == expected
    mock_get.assert_called_once()
    mock_sleep.assert_not_called()


def test_openalex_retries_connection_timeout():
    from backend.routers.publishing import fetch_openalex_work

    with (
        patch("backend.routers.publishing.urllib.request.urlopen") as mock_get,
        patch("backend.routers.publishing.time.sleep") as mock_sleep,
    ):
        mock_get.side_effect = [
            urllib.error.URLError(TimeoutError("timed out")),
            openalex_success_response(),
        ]
        work = fetch_openalex_work("10.1000/example")

    assert work["id"] == "https://openalex.org/W12345"
    assert mock_get.call_count == 2
    mock_sleep.assert_called_once_with(0.25)


def test_openalex_timeout_retry_limit():
    from fastapi import HTTPException
    from backend.routers.publishing import fetch_openalex_work

    with (
        patch(
            "backend.routers.publishing.urllib.request.urlopen",
            side_effect=TimeoutError("timed out"),
        ) as mock_get,
        patch("backend.routers.publishing.time.sleep") as mock_sleep,
    ):
        with pytest.raises(HTTPException) as exc:
            fetch_openalex_work("10.1000/example")

    assert exc.value.status_code == 502
    assert mock_get.call_count == 3
    assert mock_sleep.call_count == 2


def test_openalex_invalid_doi_never_requests_upstream():
    from fastapi import HTTPException
    from backend.routers.publishing import fetch_openalex_work

    with patch(
        "backend.routers.publishing.urllib.request.urlopen"
    ) as mock_get:
        with pytest.raises(HTTPException) as exc:
            fetch_openalex_work("invalid-doi")

    assert exc.value.status_code == 422
    mock_get.assert_not_called()


def test_openalex_mailto_configuration(monkeypatch):
    from backend.routers.publishing import fetch_openalex_work

    monkeypatch.setenv("OPENALEX_MAILTO", "research@example.com")
    with patch(
        "backend.routers.publishing.urllib.request.urlopen",
        return_value=openalex_success_response(),
    ) as mock_get:
        fetch_openalex_work("10.1000/example")

    request = mock_get.call_args.args[0]
    assert "mailto=research%40example.com" in request.full_url
    assert "mailto:research@example.com" in request.get_header("User-agent")


def test_openalex_invalid_json_not_retried():
    from fastapi import HTTPException
    from backend.routers.publishing import fetch_openalex_work

    response = MagicMock()
    response.__enter__.return_value = io.BytesIO(b"{invalid-json")
    with (
        patch(
            "backend.routers.publishing.urllib.request.urlopen",
            return_value=response,
        ) as mock_get,
        patch("backend.routers.publishing.time.sleep") as mock_sleep,
    ):
        with pytest.raises(HTTPException) as exc:
            fetch_openalex_work("10.1000/example")

    assert exc.value.status_code == 502
    mock_get.assert_called_once()
    mock_sleep.assert_not_called()
