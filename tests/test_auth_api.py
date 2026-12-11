# ============================================================
# 用户身份认证与角色权限测试

# 功能说明：
# 1. 验证 PBKDF2-SHA256 密码哈希校验
# 2. 验证 JWT 签发、有效期及无效 Token 拒绝
# 3. 验证登录成功、错误密码、未知账号和当前用户查询
# 4. 验证 researcher 与 enterprise 发布权限隔离
# 5. 验证注册密码哈希、数据库事务、企业档案绑定与 JWT
# 6. 验证重复用户名与并发唯一约束冲突的回滚
#
# 测试方式：pytest + TestClient + MagicMock（不使用真实密码）
# 测试文件：tests/test_auth_api.py
# ============================================================

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import jwt
import pytest

from backend.auth import (
    JWT_ALGORITHM,
    JWT_SECRET,
    create_access_token,
    verify_password,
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
