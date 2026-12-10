"""密码哈希与 JWT。"""
from datetime import datetime, timedelta, timezone
import uuid

import jwt
from passlib.context import CryptContext

from app.config import settings

# bcrypt truncates inputs after 72 bytes. bcrypt_sha256 preserves the complete
# 128-character policy while the legacy bcrypt scheme remains verifiable.
pwd_context = CryptContext(
    schemes=["bcrypt_sha256", "bcrypt"],
    deprecated="auto",
)

PASSWORD_MIN_LENGTH = 12
PASSWORD_MAX_LENGTH = 128


class PasswordPolicyError(ValueError):
    pass


def validate_new_password(password: str) -> str:
    if not PASSWORD_MIN_LENGTH <= len(password) <= PASSWORD_MAX_LENGTH:
        raise PasswordPolicyError(
            f"密码长度必须在 {PASSWORD_MIN_LENGTH} 到 {PASSWORD_MAX_LENGTH} 个字符之间。"
        )
    return password


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain: str, hashed: str) -> bool:
    return pwd_context.verify(plain, hashed)


def create_access_token(
    subject: str,
    token_version: int = 0,
    *,
    session_id: str | None = None,
    expires_at: datetime | None = None,
) -> str:
    expire = expires_at or (
        datetime.now(timezone.utc) + timedelta(minutes=settings.access_token_expire_minutes)
    )
    if expire.tzinfo is None:
        expire = expire.replace(tzinfo=timezone.utc)
    payload = {
        "sub": subject,
        "exp": expire,
        "iat": datetime.now(timezone.utc),
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        "ver": token_version,
        "jti": str(uuid.uuid4()),
    }
    if session_id:
        payload["sid"] = session_id
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_token(token: str) -> dict:
    return jwt.decode(
        token,
        settings.jwt_secret,
        algorithms=[settings.jwt_algorithm],
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
        options={
            "require": ["sub", "exp", "iat", "iss", "aud", "ver", "jti"],
        },
    )
