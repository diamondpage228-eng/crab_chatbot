"""Однократная миграция схемы для существующих sqlite-БД.

Base.metadata.create_all НЕ меняет уже созданные таблицы, поэтому уникальный
индекс «один человек — одна запись за джем» (uq_slots_jam_user) появляется
только в новых БД. Здесь:
 1) чистим исторические дубликаты (у пользователя несколько слотов в одном
    джеме — оставляем самую раннюю запись);
 2) создаём уникальный индекс на живой базе.
Идемпотентно.
"""

from __future__ import annotations

from loguru import logger
from sqlalchemy import text

_CLEAN_DUPES_SQL = """
UPDATE slots
SET user_id = NULL, user_name = NULL, user_username = NULL, booked_at = NULL
WHERE user_id IS NOT NULL AND id NOT IN (
    SELECT min_id FROM (
        SELECT MIN(id) AS min_id FROM slots
        WHERE user_id IS NOT NULL
        GROUP BY jam_id, user_id
    ) AS keep_ids
)
"""


async def ensure_schema_upgrades(engine) -> None:
    async with engine.begin() as conn:
        # ВАЖНО: сначала добавляем недостающие колонки, только потом любые
        # запросы, которые их используют (иначе OperationalError на старых БД).
        # sqlite умеет ADD COLUMN без перестройки таблицы. Идемпотентно.
        cols = await conn.execute(text("PRAGMA table_info(slots)"))
        existing = {row[1] for row in cols.fetchall()}
        if "user_username" not in existing:
            await conn.execute(
                text("ALTER TABLE slots ADD COLUMN user_username VARCHAR(64)")
            )
            logger.info("Миграция: добавлена колонка slots.user_username")

        res = await conn.execute(text(_CLEAN_DUPES_SQL))
        if res.rowcount:
            logger.warning(
                f"Миграция: снято {res.rowcount} дублирующих броней "
                f"(нарушение правила «одна запись на человека»)"
            )
        await conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_slots_jam_user "
                "ON slots (jam_id, user_id)"
            )
        )
        logger.info("Миграция схемы проверена (uq_slots_jam_user)")
