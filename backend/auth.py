# ============================================================
# 用户认证、资料管理与角色权限 API（v0.3.0 / S-19）
#
# 功能说明：
# 1. 支持登录、JWT 签发与当前用户查询；Token 有效期为 2 小时
# 2. 使用 PBKDF2-SHA256 验证及存储密码哈希
# 3. 支持 researcher / enterprise 自助注册，企业注册关联 enterprise 档案
# 4. 支持 GET/PATCH /auth/profile 查询和编辑允许修改的个人资料
# 5. 支持 POST /auth/password 验证旧密码并更新密码
# 6. 通过 Bearer Token 认证与 researcher / enterprise / admin 角色校验控制访问
# 7. 公开注册禁止 admin 角色；保留统一成功和错误响应结构
#
# 数据来源：app_user、enterprise
# 接口：
#   POST  /api/v1/auth/login
#   GET   /api/v1/auth/me
#   POST  /api/v1/auth/register
#   GET   /api/v1/auth/profile
#   PATCH /api/v1/auth/profile
#   POST  /api/v1/auth/password
# ============================================================

import hashlib
import hmac
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import jwt
from dotenv import load_dotenv
from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import (
    BaseModel,
    Field,
    EmailStr,
    field_validator,
    model_validator,
    ConfigDict,
)
from typing import Literal, Self
from sqlalchemy import text
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from backend.database import get_db

load_dotenv()

JWT_SECRET = os.getenv("JWT_SECRET")
if not JWT_SECRET:
    raise RuntimeError("JWT_SECRET is not configured")

JWT_ALGORITHM = "HS256"
JWT_EXPIRY_HOURS = 2

router = APIRouter(prefix="/api/v1/auth", tags=["Authentication"])
security = HTTPBearer(auto_error=False)


class UserResponse(BaseModel):
    user_id: str
    username: str
    role: Literal["researcher", "enterprise", "admin"]
    display_name: str


class LoginData(BaseModel):
    token: str
    user: UserResponse


class LoginResponse(BaseModel):
    code: Literal[0] = 0
    message: str = "success"
    data: LoginData


class MeResponse(BaseModel):
    code: Literal[0] = 0
    message: str = "success"
    data: UserResponse


class ErrorResponse(BaseModel):
    code: int
    message: str
    data: None


AUTH_401_RESPONSE = {
    "model": ErrorResponse,
    "description": "Authentication failed or token is invalid",
    "content": {
        "application/json": {
            "example": {
                "code": 40101,
                "message": "Invalid credentials",
                "data": None,
            }
        }
    },
}


AUTH_403_RESPONSE = {
    "model": ErrorResponse,
    "description": "Authenticated user lacks permission",
    "content": {
        "application/json": {
            "example": {
                "code": 40301,
                "message": "Forbidden",
                "data": None,
            }
        }
    },
}


class LoginRequest(BaseModel):
    username: str
    password: str


class ProfileUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str | None = None
    organization: str | None = None
    contact_email: EmailStr | None = None
    contact_phone: str | None = Field(
        default=None,
        min_length=6,
        max_length=32,
    )

    @field_validator(
        "display_name",
        "organization",
        mode="before",
    )
    @classmethod
    def validate_required_text(cls, value):
        if value is None:
            return value
        if isinstance(value, str):
            value = value.strip()
            if not value:
                raise ValueError("Field cannot be blank")
        return value

    @field_validator(
        "contact_email",
        "contact_phone",
        mode="before",
    )
    @classmethod
    def normalize_contact(cls, value):
        if isinstance(value, str):
            return value.strip() or None
        return value


Industry = Literal[
    "battery_manufacturing",
    "material_manufacturing",
    "ev_oem",
    "ess_integrator",
    "recycling",
    "other",
]

Region = Literal[
    "yangtze_delta",
    "pearl_river_delta",
    "beijing_tianjin_hebei",
    "chengdu_chongqing",
    "other",
    "any",
]


class RegisterRequest(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=6, max_length=64)
    role: Literal["researcher", "enterprise"]

    display_name: str = Field(min_length=1)
    organization: str = Field(min_length=1)

    contact_email: EmailStr | None = None
    contact_phone: str | None = Field(
        default=None,
        min_length=6,
        max_length=32,
    )

    industry: Industry | None = None
    region: Region | None = None

    @field_validator(
        "username",
        "display_name",
        "organization",
        mode="before",
    )
    @classmethod
    def strip_required_text(cls, value):
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator(
        "contact_email",
        "contact_phone",
        mode="before",
    )
    @classmethod
    def normalize_optional_contact(cls, value):
        if isinstance(value, str):
            return value.strip() or None
        return value

    @model_validator(mode="after")
    def require_contact_method(self) -> Self:
        if (
            self.contact_email is None
            and self.contact_phone is None
        ):
            raise ValueError(
                "At least one contact method is required"
            )
        return self



class RegisterUserResponse(BaseModel):
    user_id: str
    username: str
    role: Literal["researcher", "enterprise"]
    display_name: str
    organization: str
    is_demo: bool


class RegisterData(BaseModel):
    token: str
    user: RegisterUserResponse


class RegisterResponse(BaseModel):
    code: Literal[0] = 0
    message: str = "success"
    data: RegisterData


class ProfileData(BaseModel):
    user_id: str
    username: str
    role: Literal["researcher", "enterprise", "admin"]
    display_name: str
    organization: str
    enterprise_id: str | None
    contact_email: str | None
    contact_phone: str | None
    is_demo: bool


class ProfileResponse(BaseModel):
    code: Literal[0] = 0
    message: str = "success"
    data: ProfileData


class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str = Field(
        min_length=6,
        max_length=64,
    )


class PasswordChangeResponse(BaseModel):
    code: Literal[0] = 0
    message: str = "success"
    data: None = None


def hash_password(password: str) -> str:
    """Hash a password using the existing S-12 PBKDF2 format."""

    iterations = 260000
    salt = os.urandom(16)

    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        iterations,
    )

    return (
        f"pbkdf2_sha256${iterations}$"
        f"{salt.hex()}${digest.hex()}"
    )


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify S-12's PBKDF2-SHA256 password format."""
    try:
        algorithm, iterations, salt_hex, digest_hex = stored_hash.split("$")

        if algorithm != "pbkdf2_sha256":
            return False

        calculated = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            bytes.fromhex(salt_hex),
            int(iterations),
        )

        return hmac.compare_digest(calculated.hex(), digest_hex)
    except (ValueError, AttributeError, TypeError):
        return False


def create_access_token(user_id: str) -> str:
    expires = datetime.now(timezone.utc) + timedelta(
        hours=JWT_EXPIRY_HOURS
    )

    return jwt.encode(
        {"sub": user_id, "exp": expires},
        JWT_SECRET,
        algorithm=JWT_ALGORITHM,
    )


def find_user(db: Session, user_id: str):
    return db.execute(
        text("""
            SELECT user_id, username, role, display_name
            FROM app_user
            WHERE user_id = :user_id
        """),
        {"user_id": user_id},
    ).mappings().first()


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    db: Session = Depends(get_db),
):
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail="Not authenticated")

    try:
        payload = jwt.decode(
            credentials.credentials,
            JWT_SECRET,
            algorithms=[JWT_ALGORITHM],
        )
        user_id = payload.get("sub")

        if not isinstance(user_id, str) or not user_id:
            raise ValueError("Invalid token subject")

    except (jwt.InvalidTokenError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    user = find_user(db, user_id)

    if user is None:
        raise HTTPException(status_code=401, detail="User no longer exists")

    return dict(user)


def require_role(role: str):
    def check_role(user: dict = Depends(get_current_user)):
        if user["role"] != role:
            raise HTTPException(status_code=403, detail="Forbidden")
        return user

    return check_role


def get_user_profile(db: Session, user_id: str):
    return db.execute(
        text("""
            SELECT
                user_id,
                username,
                role,
                display_name,
                organization,
                enterprise_id,
                contact_email,
                contact_phone,
                is_demo
            FROM app_user
            WHERE user_id = :user_id
        """),
        {"user_id": user_id},
    ).mappings().first()


@router.post(
    "/login",
    response_model=LoginResponse,
    responses={
        401: AUTH_401_RESPONSE,
    },
)
def login(request: LoginRequest, db: Session = Depends(get_db)):
    user = db.execute(
        text("""
            SELECT user_id, username, password_hash, role, display_name
            FROM app_user
            WHERE username = :username
        """),
        {"username": request.username},
    ).mappings().first()

    if user is None or not verify_password(
        request.password, user["password_hash"]
    ):
        raise HTTPException(status_code=401, detail="Invalid credentials")

    public_user = {
        "user_id": user["user_id"],
        "username": user["username"],
        "role": user["role"],
        "display_name": user["display_name"],
    }

    return {
        "code": 0,
        "message": "success",
        "data": {
            "token": create_access_token(user["user_id"]),
            "user": public_user,
        },
    }


@router.get(
    "/me",
    response_model=MeResponse,
    responses={
        401: AUTH_401_RESPONSE,
    },
)
def me(user: dict = Depends(get_current_user)):
    return {
        "code": 0,
        "message": "success",
        "data": user,
    }


@router.post(
    "/register",
    response_model=RegisterResponse,
    responses={
        409: {
            "model": ErrorResponse,
            "description": "Username already exists",
        },
        422: {
            "model": ErrorResponse,
            "description": "Invalid registration data",
        },
        503: {
            "model": ErrorResponse,
            "description": "Registration not yet available",
        },
    },
)
def register(
    request: RegisterRequest,
    db: Session = Depends(get_db),
):
    """Register a researcher or enterprise user."""

    # 1. Check username availability
    existing = db.execute(
        text("""
            SELECT 1
            FROM app_user
            WHERE username = :username
        """),
        {"username": request.username},
    ).first()

    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail="Username already exists",
        )

    # 2. Prepare new identifiers
    user_id = f"user_{uuid4().hex[:12]}"
    enterprise_id = None

    # 3. Hash password before writing anything
    password_hash = hash_password(request.password)

    try:
        # 4. Enterprise users need a linked enterprise record
        if request.role == "enterprise":
            enterprise_id = f"ent_{uuid4().hex[:12]}"

            db.execute(
                text("""
                    INSERT INTO enterprise (
                        enterprise_id,
                        display_name,
                        industry,
                        size,
                        region,
                        main_business,
                        is_simulated,
                        source_note
                    )
                    VALUES (
                        :enterprise_id,
                        :display_name,
                        :industry,
                        'small',
                        :region,
                        :main_business,
                        false,
                        'user_registered'
                    )
                """),
                {
                    "enterprise_id": enterprise_id,
                    "display_name": request.organization,
                    "industry": request.industry or "other",
                    "region": request.region or "other",
                    "main_business": request.organization,
                },
            )

        # 5. Insert user and enterprise association
        db.execute(
            text("""
                INSERT INTO app_user (
                    user_id,
                    username,
                    password_hash,
                    role,
                    display_name,
                    organization,
                    enterprise_id,
                    contact_email,
                    contact_phone,
                    is_demo
                )
                VALUES (
                    :user_id,
                    :username,
                    :password_hash,
                    :role,
                    :display_name,
                    :organization,
                    :enterprise_id,
                    :contact_email,
                    :contact_phone,
                    false
                )
            """),
            {
                "user_id": user_id,
                "username": request.username,
                "password_hash": password_hash,
                "role": request.role,
                "display_name": request.display_name,
                "organization": request.organization,
                "enterprise_id": enterprise_id,
                "contact_email": (
                    str(request.contact_email)
                    if request.contact_email is not None
                    else None
                ),
                "contact_phone": request.contact_phone,
            },
        )

        # 6. Commit both inserts together
        db.commit()

    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Registration conflict",
        )

    except Exception:
        db.rollback()
        raise

    # 7. Issue token after successful commit
    token = create_access_token(user_id)

    return {
        "code": 0,
        "message": "success",
        "data": {
            "token": token,
            "user": {
                "user_id": user_id,
                "username": request.username,
                "role": request.role,
                "display_name": request.display_name,
                "organization": request.organization,
                "is_demo": False,
            },
        },
    }


@router.get(
    "/profile",
    response_model=ProfileResponse,
    responses={401: AUTH_401_RESPONSE},
)
def get_profile(
    user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    profile = get_user_profile(db, user["user_id"])

    if profile is None:
        raise HTTPException(
            status_code=404,
            detail="User not found",
        )

    return {
        "code": 0,
        "message": "success",
        "data": dict(profile),
    }


@router.patch(
    "/profile",
    response_model=ProfileResponse,
    responses={401: AUTH_401_RESPONSE},
)
def update_profile(
    request: ProfileUpdateRequest,
    user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    user_id = user["user_id"]

    updates = request.model_dump(exclude_unset=True)

    # Convert EmailStr values to ordinary strings if present.
    if updates.get("contact_email") is not None:
        updates["contact_email"] = str(updates["contact_email"])

    try:
        # Lock the current user's row to avoid concurrent contact
        # updates bypassing the at-least-one-contact rule.
        current = db.execute(
            text("""
                SELECT contact_email, contact_phone
                FROM app_user
                WHERE user_id = :user_id
                FOR UPDATE
            """),
            {"user_id": user_id},
        ).mappings().first()

        if current is None:
            raise HTTPException(
                status_code=404,
                detail="User not found",
            )

        email = updates.get(
            "contact_email", current["contact_email"]
        )
        phone = updates.get(
            "contact_phone", current["contact_phone"]
        )

        if not email and not phone:
            raise HTTPException(
                status_code=422,
                detail="At least one contact method is required",
            )

        if updates:
            allowed_fields = {
                "display_name",
                "organization",
                "contact_email",
                "contact_phone",
            }

            # Field names are selected only from a fixed whitelist.
            assignments = ", ".join(
                f"{field} = :{field}"
                for field in updates
                if field in allowed_fields
            )

            db.execute(
                text(f"""
                    UPDATE app_user
                    SET {assignments}
                    WHERE user_id = :user_id
                """),
                {"user_id": user_id, **updates},
            )

        profile = get_user_profile(db, user_id)
        db.commit()

    except Exception:
        db.rollback()
        raise

    return {
        "code": 0,
        "message": "success",
        "data": dict(profile),
    }


@router.post(
    "/password",
    response_model=PasswordChangeResponse,
    responses={401: AUTH_401_RESPONSE},
)
def change_password(
    request: PasswordChangeRequest,
    user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        stored = db.execute(
            text("""
                SELECT password_hash
                FROM app_user
                WHERE user_id = :user_id
                FOR UPDATE
            """),
            {"user_id": user["user_id"]},
        ).mappings().first()

        if stored is None:
            raise HTTPException(
                status_code=401,
                detail="Invalid credentials",
            )

        if not verify_password(
            request.current_password,
            stored["password_hash"],
        ):
            raise HTTPException(
                status_code=400,
                detail="Incorrect current password",
            )

        if request.current_password == request.new_password:
            raise HTTPException(
                status_code=422,
                detail="New password must be different",
            )

        new_hash = hash_password(request.new_password)

        db.execute(
            text("""
                UPDATE app_user
                SET password_hash = :password_hash
                WHERE user_id = :user_id
            """),
            {
                "password_hash": new_hash,
                "user_id": user["user_id"],
            },
        )

        db.commit()

    except Exception:
        db.rollback()
        raise

    return {
        "code": 0,
        "message": "success",
        "data": None,
    }
