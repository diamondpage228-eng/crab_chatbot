"""Асинхронный движок БД и сессии.

Локально — sqlite+aiosqlite, на проде — postgresql+asyncpg.
Строка подключения берётся из env DATABASE_URL.
"""

from __future__ import annotations

from pathlib import Path
from typing import AsyncIterator

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import get_settings
from app.db.models import Base

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        settings = get_settings()
        url = settings.database_url
        kwargs: dict = {"echo": False}
        if url.startswith("sqlite"):
            # гарантируем существование папки для файловой sqlite-БД
            path_part = url.split("///")[-1]
            if path_part and not path_part.startswith(":memory:"):
                Path(path_part).parent.mkdir(parents=True, exist_ok=True)
        _engine = create_async_engine(url, **kwargs)
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            bind=get_engine(),
            expire_on_commit=False,
            autoflush=False,
        )
    return _session_factory


# ВНИМАНИЕ: session_scope НЕЛЬЗЯ использовать как `async for` — в Python тело
# цикла с генератором-контекстным менеджером выполняется ПОВТОРНО на каждой
# итерации (после yield), поэтому commit/rollback вызывались до выхода из
# блока и все изменения откатывались. Отсюда баг «пишет успешно, но в БД
# ничего не появляется». Правильное использование:
#   async with session_scope() as session: ...

from contextlib import asynccontextmanager


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Контекстный менеджер: commit на успех, rollback на исключение."""
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def init_db() -> None:
    """Создаёт таблицы (для dev; на проде можно заменить миграциями)."""
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    # Доп. миграции для уже существующих БД (уникальный индекс и чистка дубликатов)
    from app.services.migration import ensure_schema_upgrades

    await ensure_schema_upgrades(engine)


async def dispose_engine() -> None:
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None
