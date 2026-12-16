"""Целостность данных активного джема.

Правило «один человек — одна запись за джем» должно выполняться всегда.
Старые версии кода (баг с rollback до commit) или ручные правки могли оставить
дубликаты: у одного user_id несколько занятых слотов в одном джеме. При
отрисовке таблицы это выглядит как «запись не появляется / можно занять много
слотов». Функция ниже чинит это при /refresh и перед публикацией таблицы.
"""

from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from loguru import logger

from app.db.models import Slot


async def dedupe_user_bookings(session: AsyncSession, jam_id: int) -> int:
    """Оставить пользователю один слот (самый ранний по starts_at, затем id).

    Возвращает количество снятых дублирующих броней. Идемпотентно.
    """
    booked = await session.execute(
        select(Slot).where(
            Slot.jam_id == jam_id, Slot.user_id.is_not(None)
        )
    )
    by_user: dict[int, list[Slot]] = {}
    for s in booked.scalars():
        by_user.setdefault(s.user_id, []).append(s)

    drop_ids: list[int] = []
    for uid, slots in by_user.items():
        slots.sort(key=lambda x: (x.starts_at, x.id))
        drop_ids.extend(s.id for s in slots[1:])
    if not drop_ids:
        return 0
    await session.execute(
        update(Slot)
        .where(Slot.id.in_(drop_ids))
        .values(user_id=None, user_name=None, user_username=None, booked_at=None)
    )
    await session.flush()
    logger.warning(
        f"Дедупликация джема {jam_id}: снято {len(drop_ids)} лишних броней "
        f"(нарушение «одна запись на человека»)"
    )
    return len(drop_ids)
