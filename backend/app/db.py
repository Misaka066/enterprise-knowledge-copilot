"""异步数据库引擎与 session 工厂。"""
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import settings

engine = create_async_engine(
    settings.database_url,
    echo=settings.debug,
    pool_pre_ping=True,
    pool_size=settings.database_pool_size,
    max_overflow=settings.database_max_overflow,
    pool_timeout=settings.database_pool_timeout,
)

SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


@asynccontextmanager
async def detached_session(db: AsyncSession) -> AsyncIterator[AsyncSession]:
    """Create a session whose lifetime is independent from the HTTP response."""

    if not isinstance(db, AsyncSession):
        # Lightweight route tests provide small session adapters.
        yield db
        return
    bind = getattr(db, "bind", None)
    if bind is None:
        # Unbound AsyncSession is another test seam.
        yield db
        return
    session_factory = async_sessionmaker(bind, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        yield session


@asynccontextmanager
async def isolated_read_session(db: AsyncSession) -> AsyncIterator[AsyncSession]:
    """Use the caller's bind without sharing its transaction or identity map."""
    if isinstance(db, AsyncSession) and db.in_transaction():
        raise RuntimeError("isolated_read_session_requires_inactive_transaction")
    bind = getattr(db, "bind", None)
    if not isinstance(db, AsyncSession) or not isinstance(bind, (AsyncEngine, AsyncConnection)):
        # Lightweight test adapters keep their existing seam. Production
        # SessionLocal instances always take the isolated branch below.
        yield db
        return
    read_bind = bind.engine if isinstance(bind, AsyncConnection) else bind
    read_factory = async_sessionmaker(
        read_bind,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    async with read_factory() as read_db:
        yield read_db


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with SessionLocal() as session:
        yield session
