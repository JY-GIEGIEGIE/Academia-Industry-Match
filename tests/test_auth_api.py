# ============================================================
# 用户身份认证、角色权限、资料管理、密码修改、管理员角色与权限控制测试测试

# 功能说明：
# 1. 验证 PBKDF2-SHA256 密码哈希校验
# 2. 验证 JWT 签发、有效期及无效 Token 拒绝
# 3. 验证登录成功、错误密码、未知账号和当前用户查询
# 4. 验证 researcher 与 enterprise 发布权限隔离
# 5. 验证注册密码哈希、数据库事务、企业档案绑定与 JWT
# 6. 验证重复用户名与并发唯一约束冲突的回滚
# 7. 验证 GET /auth/profile 获取当前用户资料
# 8. 验证 PATCH /auth/profile 部分更新与联系方式校验
# 9. 验证不可修改用户 ID、角色及企业绑定关系
# 10. 验证 POST /auth/password 的原密码和新密码校验
# 11. 检查数据库提交、回滚及密码哈希安全性
# 12. 验证 400 / 401 / 422 错误响应格式
# 13. 验证 admin 角色能够通过管理员权限校验
# 14. 验证 researcher / enterprise 无法访问管理员接口
# 15. 验证未认证用户返回 401/40101
# 16. 验证公开注册不能创建 admin 账号
# 17. 验证管理员角色兼容 UserResponse
#
# 测试方式：pytest + TestClient + MagicMock（不使用真实密码）
# 测试文件：tests/test_auth_api.py
# ============================================================

from datetime import datetime, timedelta, timezone
from unittest.mock import patch, MagicMock

import jwt
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.auth import (
    JWT_ALGORITHM,
    JWT_SECRET,
    create_access_token,
    verify_password,
    hash_password,
    UserResponse,
    RegisterRequest,
    get_current_user,
    require_role,
)
from tests.conftest import RESEARCHER

def make_hash(password):
    import hashlib

    salt = bytes.fromhex("00112233445566778899aabbccddeeff")
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode(),
        salt,
        260000,
    )

    return (
        f"pbkdf2_sha256$260000$"
        f"{salt.hex()}${digest.hex()}"
    )


def test_password_correct():
    assert verify_password("test-password", make_hash("test-password"))


def test_password_wrong():
    assert not verify_password("wrong", make_hash("test-password"))


@pytest.mark.parametrize(
    "stored",
    ["", "invalid", "sha256$100$a$b", None],
)
def test_invalid_password_hash(stored):
    assert not verify_password("password", stored)


def test_jwt_subject():
    token = create_access_token(RESEARCHER["user_id"])
    payload = jwt.decode(
        token,
        JWT_SECRET,
        algorithms=[JWT_ALGORITHM],
    )

    assert payload["sub"] == RESEARCHER["user_id"]


def test_jwt_expiration():
    token = create_access_token(RESEARCHER["user_id"])
    payload = jwt.decode(
        token,
        JWT_SECRET,
        algorithms=[JWT_ALGORITHM],
    )

    expiry = datetime.fromtimestamp(
        payload["exp"],
        timezone.utc,
    )

    remaining = expiry - datetime.now(timezone.utc)

    assert timedelta(hours=1, minutes=59) <= remaining
    assert remaining <= timedelta(hours=2)


def test_login_success(client, db):
    db.execute.return_value.mappings.return_value.first.return_value = {
        **RESEARCHER,
        "password_hash": make_hash("password123"),
    }

    response = client.post(
        "/api/v1/auth/login",
        json={
            "username": "research_demo",
            "password": "password123",
        },
    )

    assert response.status_code == 200
    data = response.json()["data"]

    assert data["user"]["role"] == "researcher"
    assert isinstance(data["token"], str)


def test_login_wrong_password(client, db):
    db.execute.return_value.mappings.return_value.first.return_value = {
        **RESEARCHER,
        "password_hash": make_hash("correct"),
    }

    response = client.post(
        "/api/v1/auth/login",
        json={
            "username": "research_demo",
            "password": "wrong",
        },
    )

    assert response.status_code == 401


def test_login_unknown_user(client, db):
    db.execute.return_value.mappings.return_value.first.return_value = None

    response = client.post(
        "/api/v1/auth/login",
        json={"username": "unknown", "password": "wrong"},
    )

    assert response.status_code == 401


def test_me_without_token(client):
    response = client.get("/api/v1/auth/me")

    assert response.status_code == 401


def test_me_valid_token(client):
    token = create_access_token(RESEARCHER["user_id"])

    with patch(
        "backend.auth.find_user",
        return_value=RESEARCHER,
    ):
        response = client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 200
    assert response.json()["data"]["role"] == "researcher"


def test_expired_token(client):
    token = jwt.encode(
        {
            "sub": RESEARCHER["user_id"],
            "exp": datetime.now(timezone.utc)
            - timedelta(seconds=10),
        },
        JWT_SECRET,
        algorithm=JWT_ALGORITHM,
    )

    response = client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 401


def test_invalid_token(client):
    response = client.get(
        "/api/v1/auth/me",
        headers={"Authorization": "Bearer invalid"},
    )

    assert response.status_code == 401


def test_researcher_cannot_publish_demand(researcher):
    response = researcher.post(
        "/api/v1/demands",
        json={"demand_id": "dem_001", "updates": {}},
    )

    assert response.status_code == 403


def test_enterprise_cannot_publish_achievement(enterprise):
    response = enterprise.post(
        "/api/v1/achievements",
        json={"achievement_id": "ach_001", "updates": {}},
    )

    assert response.status_code == 403


# -------- S-20: Registration implementation tests --------

from sqlalchemy.exc import IntegrityError

from backend.auth import hash_password

REGISTER_PAYLOAD = {
    "username": "new_researcher",
    "password": "strong-password-123",
    "role": "researcher",
    "display_name": "New Researcher",
    "organization": "Research Institute",
    "contact_email": "new-researcher@example.com",
}


def registration_sql_calls(db, table):
    """Return SQL parameter dicts for INSERTs targeting the given table."""
    return [
        call.args[1]
        for call in db.execute.call_args_list
        if f"INSERT INTO {table}" in str(call.args[0])
    ]


def test_hash_password_compatible_with_login():
    stored = hash_password("strong-password-123")
    assert stored.startswith("pbkdf2_sha256$260000$")
    assert verify_password("strong-password-123", stored)
    assert not verify_password("wrong-password", stored)
    assert "strong-password-123" not in stored
    assert hash_password("strong-password-123") != stored


def test_register_researcher_inserts_user_and_returns_jwt(client, db):
    db.execute.return_value.first.return_value = None
    response = client.post("/api/v1/auth/register", json=REGISTER_PAYLOAD)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["code"] == 0
    assert body["message"] == "success"
    user = body["data"]["user"]
    assert user["role"] == "researcher"
    assert user["username"] == REGISTER_PAYLOAD["username"]
    assert user["organization"] == REGISTER_PAYLOAD["organization"]
    assert user["is_demo"] is False
    assert user["user_id"]

    payload = jwt.decode(
        body["data"]["token"], JWT_SECRET, algorithms=[JWT_ALGORITHM]
    )
    assert payload["sub"] == user["user_id"]
    assert payload["exp"] > datetime.now(timezone.utc).timestamp()

    inserts = registration_sql_calls(db, "app_user")
    assert len(inserts) == 1
    assert registration_sql_calls(db, "enterprise") == []
    values = inserts[0]
    assert values["enterprise_id"] is None
    assert values["user_id"] == user["user_id"]
    assert values["role"] == "researcher"
    assert verify_password(REGISTER_PAYLOAD["password"], values["password_hash"])
    assert values["password_hash"] != REGISTER_PAYLOAD["password"]
    db.commit.assert_called_once()
    db.rollback.assert_not_called()


def test_register_enterprise_creates_linked_profile_atomically(client, db):
    db.execute.return_value.first.return_value = None
    payload = {
        **REGISTER_PAYLOAD,
        "username": "new_enterprise",
        "role": "enterprise",
        "organization": "Battery Company",
        "industry": "battery_manufacturing",
        "region": "yangtze_delta",
    }
    response = client.post("/api/v1/auth/register", json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["user"]["role"] == "enterprise"

    enterprise_values = registration_sql_calls(db, "enterprise")
    user_values = registration_sql_calls(db, "app_user")
    assert len(enterprise_values) == len(user_values) == 1
    ent, user = enterprise_values[0], user_values[0]
    assert user["enterprise_id"] == ent["enterprise_id"]
    assert ent["enterprise_id"]
    assert ent["display_name"] == "Battery Company"
    assert ent["main_business"] == "Battery Company"
    assert ent["industry"] == "battery_manufacturing"
    assert ent["region"] == "yangtze_delta"

    # Both INSERTs occur before a single commit, in the same DB session.
    sql_sequence = [str(c.args[0]) for c in db.execute.call_args_list]
    assert next(i for i, sql in enumerate(sql_sequence) if "INSERT INTO enterprise" in sql) < next(
        i for i, sql in enumerate(sql_sequence) if "INSERT INTO app_user" in sql
    )
    db.commit.assert_called_once()
    db.rollback.assert_not_called()


def test_register_enterprise_uses_frozen_defaults(client, db):
    db.execute.return_value.first.return_value = None
    payload = {
        **REGISTER_PAYLOAD,
        "username": "new_enterprise_default",
        "role": "enterprise",
        "industry": None,
        "region": None,
    }
    response = client.post("/api/v1/auth/register", json=payload)
    assert response.status_code == 200, response.text
    enterprise_values = registration_sql_calls(db, "enterprise")[0]
    assert enterprise_values["industry"] == "other"
    assert enterprise_values["region"] == "other"
    sql_text = next(
        str(call.args[0]) for call in db.execute.call_args_list
        if "INSERT INTO enterprise" in str(call.args[0])
    )
    assert "'small'" in sql_text
    assert "'user_registered'" in sql_text
    assert "false" in sql_text.lower()


def test_register_duplicate_username_is_409_without_writes(client, db):
    db.execute.return_value.first.return_value = (1,)
    response = client.post("/api/v1/auth/register", json=REGISTER_PAYLOAD)
    assert response.status_code == 409, response.text
    assert response.json()["code"] == 40901
    assert response.json()["data"] is None
    assert registration_sql_calls(db, "app_user") == []
    assert registration_sql_calls(db, "enterprise") == []
    db.commit.assert_not_called()


def test_register_concurrent_username_conflict_rolls_back(client, db):
    db.execute.return_value.first.return_value = None

    def execute(query, params):
        if "INSERT INTO app_user" in str(query):
            raise IntegrityError(str(query), params, Exception("unique violation"))
        from unittest.mock import MagicMock
        result = MagicMock()
        result.first.return_value = None
        return result

    db.execute.side_effect = execute
    response = client.post("/api/v1/auth/register", json=REGISTER_PAYLOAD)
    assert response.status_code == 409, response.text
    assert response.json()["code"] == 40901
    db.rollback.assert_called_once()
    db.commit.assert_not_called()


def test_register_enterprise_insert_failure_rolls_back(client, db):
    db.execute.return_value.first.return_value = None

    def execute(query, params):
        if "INSERT INTO app_user" in str(query):
            raise IntegrityError(str(query), params, Exception("unique violation"))
        from unittest.mock import MagicMock
        result = MagicMock()
        result.first.return_value = None
        return result

    db.execute.side_effect = execute
    response = client.post(
        "/api/v1/auth/register",
        json={**REGISTER_PAYLOAD, "role": "enterprise"},
    )
    assert response.status_code == 409, response.text
    assert len(registration_sql_calls(db, "enterprise")) == 1
    db.rollback.assert_called_once()
    db.commit.assert_not_called()


def test_register_rejects_admin_without_sql(client, db):
    response = client.post(
        "/api/v1/auth/register",
        json={**REGISTER_PAYLOAD, "role": "admin"},
    )
    assert response.status_code == 422
    assert response.json()["code"] == 42201
    db.execute.assert_not_called()


PROFILE = {
    "user_id": "user_research_demo",
    "username": "research_demo",
    "role": "researcher",
    "display_name": "Test Researcher",
    "organization": "Warwick University",
    "enterprise_id": None,
    "contact_email": "researcher@example.com",
    "contact_phone": None,
    "is_demo": False,
}


def mock_query_result(row):
    """Create a mocked SQLAlchemy query result."""
    result = MagicMock()
    result.mappings.return_value.first.return_value = row
    return result


def assert_auth_error(response, status):
    assert response.status_code == status, response.text
    body = response.json()
    assert body["code"] == status * 100 + 1
    assert isinstance(body["message"], str)
    assert body["data"] is None


def test_get_profile_success(client, login_as, db):
    login_as(RESEARCHER)

    db.execute.return_value = mock_query_result(PROFILE)

    response = client.get("/api/v1/auth/profile")

    assert response.status_code == 200
    body = response.json()

    assert body["code"] == 0
    assert body["message"] == "success"
    assert body["data"] == PROFILE


def test_get_profile_without_auth(client):
    response = client.get("/api/v1/auth/profile")
    assert_auth_error(response, 401)


def test_get_profile_user_not_found(client, login_as, db):
    login_as(RESEARCHER)

    db.execute.return_value = mock_query_result(None)

    response = client.get("/api/v1/auth/profile")

    assert_auth_error(response, 404)


def test_get_profile_only_current_user(client, login_as, db):
    login_as(RESEARCHER)

    db.execute.return_value = mock_query_result(PROFILE)

    response = client.get("/api/v1/auth/profile")

    assert response.status_code == 200

    # The database lookup must use the authenticated user ID.
    params = db.execute.call_args.args[1]
    assert params["user_id"] == RESEARCHER["user_id"]


def test_patch_profile_success(client, login_as, db):
    login_as(RESEARCHER)

    updated = {
        **PROFILE,
        "display_name": "Updated Researcher",
    }

    db.execute.side_effect = [
        mock_query_result(PROFILE),  # SELECT ... FOR UPDATE
        MagicMock(),                # UPDATE
        mock_query_result(updated), # SELECT updated profile
    ]

    response = client.patch(
        "/api/v1/auth/profile",
        json={"display_name": "Updated Researcher"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["display_name"] == (
        "Updated Researcher"
    )

    db.commit.assert_called_once()

    # Verify the UPDATE parameters.
    update_params = db.execute.call_args_list[1].args[1]
    assert update_params["display_name"] == "Updated Researcher"
    assert update_params["user_id"] == RESEARCHER["user_id"]


def test_patch_profile_partial_update(client, login_as, db):
    login_as(RESEARCHER)

    updated = {
        **PROFILE,
        "organization": "New University",
    }

    db.execute.side_effect = [
        mock_query_result(PROFILE),
        MagicMock(),
        mock_query_result(updated),
    ]

    response = client.patch(
        "/api/v1/auth/profile",
        json={"organization": "New University"},
    )

    assert response.status_code == 200, response.text

    update_params = db.execute.call_args_list[1].args[1]

    assert update_params["organization"] == "New University"
    assert "display_name" not in update_params
    assert "contact_email" not in update_params
    assert "contact_phone" not in update_params


def test_patch_profile_clear_one_contact(
    client, login_as, db
):
    login_as(RESEARCHER)

    updated = {
        **PROFILE,
        "contact_email": None,
        "contact_phone": "+441234567890",
    }

    current = {
        **PROFILE,
        "contact_phone": "+441234567890",
    }

    db.execute.side_effect = [
        mock_query_result(current),
        MagicMock(),
        mock_query_result(updated),
    ]

    response = client.patch(
        "/api/v1/auth/profile",
        json={"contact_email": None},
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["contact_email"] is None

    db.commit.assert_called_once()


def test_patch_profile_rejects_no_contacts(
    client, login_as, db
):
    login_as(RESEARCHER)

    db.execute.return_value = mock_query_result(PROFILE)

    response = client.patch(
        "/api/v1/auth/profile",
        json={"contact_email": None},
    )

    assert_auth_error(response, 422)

    db.commit.assert_not_called()
    db.rollback.assert_called_once()


@pytest.mark.parametrize(
    "field,value",
    [
        ("user_id", "another_user"),
        ("username", "another_username"),
        ("role", "admin"),
        ("enterprise_id", "ent_001"),
        ("is_demo", True),
    ],
)
def test_patch_profile_rejects_protected_fields(
    client, login_as, field, value
):
    login_as(RESEARCHER)

    response = client.patch(
        "/api/v1/auth/profile",
        json={field: value},
    )

    assert_auth_error(response, 422)


@pytest.mark.parametrize(
    "field,value",
    [
        ("display_name", "   "),
        ("organization", ""),
        ("contact_email", "invalid-email"),
        ("contact_phone", "123"),
    ],
)
def test_patch_profile_rejects_invalid_values(
    client, login_as, field, value
):
    login_as(RESEARCHER)

    response = client.patch(
        "/api/v1/auth/profile",
        json={field: value},
    )

    assert_auth_error(response, 422)


def test_patch_profile_without_auth(client):
    response = client.patch(
        "/api/v1/auth/profile",
        json={"display_name": "New Name"},
    )

    assert_auth_error(response, 401)


def test_patch_profile_database_failure(
    client, login_as, db
):
    login_as(RESEARCHER)

    db.execute.side_effect = [
        mock_query_result(PROFILE),
        RuntimeError("Simulated database error"),
    ]

    # Server exceptions may be re-raised by TestClient.
    with pytest.raises(RuntimeError):
        client.patch(
            "/api/v1/auth/profile",
            json={"display_name": "New Name"},
        )

    db.rollback.assert_called_once()
    db.commit.assert_not_called()


def test_password_hash_roundtrip():
    password = "newSecurePassword123"

    stored_hash = hash_password(password)

    assert stored_hash.startswith("pbkdf2_sha256$")
    assert verify_password(password, stored_hash)
    assert not verify_password("wrong", stored_hash)
    assert password not in stored_hash


def test_password_change_success(client, login_as, db):
    login_as(RESEARCHER)

    current_hash = make_hash("oldPassword123")

    db.execute.side_effect = [
        mock_query_result({"password_hash": current_hash}),
        MagicMock(),
    ]

    response = client.post(
        "/api/v1/auth/password",
        json={
            "current_password": "oldPassword123",
            "new_password": "newPassword456",
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["code"] == 0
    assert response.json()["data"] is None

    db.commit.assert_called_once()

    update_params = db.execute.call_args_list[1].args[1]
    new_hash = update_params["password_hash"]

    assert new_hash != current_hash
    assert verify_password("newPassword456", new_hash)
    assert not verify_password("oldPassword123", new_hash)


def test_password_change_wrong_current(
    client, login_as, db
):
    login_as(RESEARCHER)

    db.execute.return_value = mock_query_result({
        "password_hash": make_hash("correctPassword"),
    })

    response = client.post(
        "/api/v1/auth/password",
        json={
            "current_password": "wrongPassword",
            "new_password": "newPassword123",
        },
    )

    assert_auth_error(response, 400)

    db.commit.assert_not_called()
    db.rollback.assert_called_once()


def test_password_change_rejects_same_password(
    client, login_as, db
):
    login_as(RESEARCHER)

    db.execute.return_value = mock_query_result({
        "password_hash": make_hash("samePassword123"),
    })

    response = client.post(
        "/api/v1/auth/password",
        json={
            "current_password": "samePassword123",
            "new_password": "samePassword123",
        },
    )

    assert_auth_error(response, 422)

    db.commit.assert_not_called()
    db.rollback.assert_called_once()


@pytest.mark.parametrize(
    "new_password",
    ["short", "x" * 65],
)
def test_password_change_invalid_length(
    client, login_as, new_password
):
    login_as(RESEARCHER)

    response = client.post(
        "/api/v1/auth/password",
        json={
            "current_password": "oldPassword123",
            "new_password": new_password,
        },
    )

    assert_auth_error(response, 422)


def test_password_change_without_auth(client):
    response = client.post(
        "/api/v1/auth/password",
        json={
            "current_password": "oldPassword123",
            "new_password": "newPassword456",
        },
    )

    assert_auth_error(response, 401)


def test_password_change_database_failure(
    client, login_as, db
):
    login_as(RESEARCHER)

    db.execute.side_effect = [
        mock_query_result({
            "password_hash": make_hash("oldPassword123"),
        }),
        RuntimeError("Simulated database error"),
    ]

    with pytest.raises(RuntimeError):
        client.post(
            "/api/v1/auth/password",
            json={
                "current_password": "oldPassword123",
                "new_password": "newPassword456",
            },
        )

    db.rollback.assert_called_once()
    db.commit.assert_not_called()


ADMIN = {
    "user_id": "user_admin_demo",
    "username": "admin_demo",
    "role": "admin",
    "display_name": "Admin User",
}


def make_admin_test_client(user=None):
    """Create an isolated endpoint for testing RBAC."""

    test_app = FastAPI()

    @test_app.get("/admin-only")
    def admin_only(
        current_user: dict = Depends(require_role("admin")),
    ):
        return {
            "code": 0,
            "message": "success",
            "data": {"user_id": current_user["user_id"]},
        }

    if user is not None:
        test_app.dependency_overrides[get_current_user] = (
            lambda: user
        )

    return TestClient(test_app)


def test_admin_role_allowed():
    client = make_admin_test_client(ADMIN)

    response = client.get("/admin-only")

    assert response.status_code == 200
    assert response.json()["data"]["user_id"] == (
        ADMIN["user_id"]
    )


@pytest.mark.parametrize(
    "user",
    [
        RESEARCHER,
        {
            "user_id": "user_enterprise_demo",
            "username": "enterprise_demo",
            "role": "enterprise",
            "display_name": "Enterprise User",
        },
    ],
)
def test_non_admin_roles_forbidden(user):
    client = make_admin_test_client(user)

    response = client.get("/admin-only")

    assert response.status_code == 403


def test_admin_requires_authentication():
    client = make_admin_test_client()

    response = client.get("/admin-only")

    assert response.status_code == 401


def test_admin_user_response_model():
    user = UserResponse.model_validate(ADMIN)

    assert user.role == "admin"
    assert user.user_id == "user_admin_demo"


def test_public_registration_rejects_admin():
    with pytest.raises(ValidationError):
        RegisterRequest.model_validate({
            "username": "new_admin",
            "password": "securepassword123",
            "role": "admin",
            "display_name": "Admin",
            "organization": "University",
            "contact_email": "admin@example.com",
        })
