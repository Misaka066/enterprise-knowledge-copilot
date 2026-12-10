"""Seed 管理员账号。

运行:
    python -m scripts.seed_admin
"""
import asyncio
import os

from sqlalchemy import select

from app.config import settings
from app.db import SessionLocal, engine
from app.models.user import User
from app.security import PasswordPolicyError, hash_password, validate_new_password


DEFAULT_ADMIN_EMAIL = "admin@example.com"
DEFAULT_ADMIN_PASSWORD = "admin-demo-2026"


def resolve_admin_credentials(
    env: os._Environ[str] | dict[str, str], *, debug: bool
) -> tuple[str, str]:
    admin_email = env.get("ADMIN_EMAIL", DEFAULT_ADMIN_EMAIL)
    admin_password = env.get("ADMIN_PASSWORD", DEFAULT_ADMIN_PASSWORD)
    if not debug:
        if (
            "ADMIN_EMAIL" not in env
            or "ADMIN_PASSWORD" not in env
            or not admin_email.strip()
            or not admin_password
        ):
            raise RuntimeError("ADMIN_EMAIL and ADMIN_PASSWORD are required when DEBUG=false")
        if (
            admin_email == DEFAULT_ADMIN_EMAIL
            or admin_password == DEFAULT_ADMIN_PASSWORD
        ):
            raise RuntimeError("Default admin credentials are not allowed when DEBUG=false")
    return admin_email, admin_password


async def main() -> None:
    admin_email, admin_password = resolve_admin_credentials(os.environ, debug=settings.debug)

    async with SessionLocal() as db:
        existing = await db.scalar(select(User).where(User.email == admin_email))
        if existing is None:
            try:
                validate_new_password(admin_password)
            except PasswordPolicyError as exc:
                raise RuntimeError(str(exc)) from exc
            db.add(
                User(
                    email=admin_email,
                    hashed_password=hash_password(admin_password),
                    display_name="Admin",
                    role="admin",
                )
            )
            await db.commit()
            print(f"Seeded admin user: {admin_email}")
        else:
            print(f"Admin user already exists: {admin_email}")

    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
