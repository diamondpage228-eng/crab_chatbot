"""Репозиторий: доступ к данным (jam/slot/reminder).

Все методы принимают готовую AsyncSession — транзакционностью управляет сервисный слой.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import Jam, Reminder, Slot


async def get_active_jam(session: AsyncSession) -> Jam | None:
    """Активный джем вместе со слотами (без lazy IO — безопасно для asyncio)."""
    res = await session.execute(
        select(Jam)
        .where(Jam.is_active.is_(True))
        .options(selectinload(Jam.slots))
        .order_by(Jam.starts_at.desc())
        .limit(1)
    )
    return res.unique().scalar_one_or_none()


async def get_jam_by_id(session: AsyncSession, jam_id: int) -> Jam | None:
    res = await session.execute(
        select(Jam).where(Jam.id == jam_id).options(selectinload(Jam.slots))
    )
    return res.unique().scalar_one_or_none()


async def get_slot(session: AsyncSession, slot_id: int) -> Slot | None:
    res = await session.execute(select(Slot).where(Slot.id == slot_id))
    return res.scalar_one_or_none()


async def get_jam_with_fresh_slots(session: AsyncSession, jam_id: int) -> Jam | None:
    """Джем + слоты в актуальном состоянии (после bulk-UPDATE броней/освобождений).

    try_book_slot/release_slot выполняют UPDATE напрямую, минуя объекты ORM;
    с expire_on_commit=False они остались бы устаревшими в identity map.

    ВАЖНО: здесь НЕЛЬЗЯ делать session.rollback()/commit() — вызывающий код
    (хендлеры book/cancel) ещё не зафиксировал бронь, и rollback уничтожил бы
    её целиком (именно так выглядел баг «пишет успешно, но в БД ничего»).
    Принудительный перечит строк делаем через populate_existing(): SELECT идёт
    в той же незавершённой транзакции, видит собственные UPDATE и обновляет
    объекты в identity map — без lazy IO и MissingGreenlet.
    """
    await session.flush()  # гарантируем, что все pending-изменения в транзакции
    res = await session.execute(
        select(Jam)
        .where(Jam.id == jam_id)
        .options(selectinload(Jam.slots))
        .execution_options(populate_existing=True)
    )
    jam = res.unique().scalar_one_or_none()
    return jam


async def _get_jam_with_fresh_slots_legacy(session: AsyncSession, jam_id: int) -> Jam | None:
    """(не используется) Старая версия с rollback — опасна до коммита брони."""
    await session.rollback()
    jam = await get_jam_by_id(session, jam_id)
    if jam is not None:
        await session.refresh(jam)
        for slot in jam.slots:
            await session.refresh(slot)
    return jam


async def get_user_slots_in_jam(session: AsyncSession, jam_id: int, user_id: int) -> list[Slot]:
    res = await session.execute(
        select(Slot).where(Slot.jam_id == jam_id, Slot.user_id == user_id)
    )
    return list(res.scalars().all())


async def create_jam(
    session: AsyncSession,
    starts_at: datetime,
    ends_at: datetime,
    chat_id: int,
) -> Jam:
    jam = Jam(starts_at=starts_at, ends_at=ends_at, chat_id=chat_id, is_active=True)
    session.add(jam)
    await session.flush()
    return jam


async def create_slots(
    session: AsyncSession,
    jam_id: int,
    times: list[tuple[datetime, datetime]],
    instruments: list[str],
) -> list[Slot]:
    slots = [
        Slot(jam_id=jam_id, instrument=inst, starts_at=starts, ends_at=ends)
        for (starts, ends) in times
        for inst in instruments
    ]
    session.add_all(slots)
    await session.flush()
    return slots


async def deactivate_other_jams(session: AsyncSession, keep_jam_id: int) -> None:
    await session.execute(
        update(Jam)
        .where(Jam.id != keep_jam_id, Jam.is_active.is_(True))
        .values(is_active=False)
    )


async def set_jam_message(session: AsyncSession, jam_id: int, message_id: int) -> None:
    await session.execute(update(Jam).where(Jam.id == jam_id).values(message_id=message_id))


async def set_all_jams_chat_id(session: AsyncSession, new_chat_id: int) -> int:
    """Массово обновляет chat_id у всех джемов (миграция группы -> супергруппа)."""
    res = await session.execute(update(Jam).values(chat_id=new_chat_id))
    return res.rowcount or 0


async def list_distinct_jam_chat_ids(session: AsyncSession) -> list[int]:
    res = await session.execute(select(Jam.chat_id).distinct())
    return [row[0] for row in res.all()]


async def try_book_slot(
    session: AsyncSession,
    jam_id: int,
    slot_id: int,
    user_id: int,
    user_name: str,
    booked_at: datetime,
    user_username: str | None = None,
) -> bool:
    """Атомарное бронирование ОДНИМ SQL-запросом.

    Условия в WHERE закрывают обе гонки без отдельной проверки SELECT'ом:
    - слот свободен (user_id IS NULL) — защита от двойного бронирования;
    - у пользователя НЕТ другой записи в этом джеме (NOT EXISTS) —
      правило «один человек — одна запись» выполняется на уровне БД,
      даже если два клика/два процесса пришли одновременно.
    Возвращает True, если бронь удалась.
    """
    already = (
        select(Slot.id)
        .where(Slot.jam_id == jam_id, Slot.user_id == user_id)
        .limit(1)
        .exists()
    )
    res = await session.execute(
        update(Slot)
        .where(
            Slot.id == slot_id,
            Slot.jam_id == jam_id,
            Slot.user_id.is_(None),
            ~already,
        )
        .values(
            user_id=user_id,
            user_name=user_name,
            user_username=user_username,
            booked_at=booked_at,
        )
    )
    return res.rowcount == 1


async def release_slot(session: AsyncSession, slot_id: int) -> bool:
    res = await session.execute(
        update(Slot)
        .where(Slot.id == slot_id)
        .values(user_id=None, user_name=None, user_username=None, booked_at=None)
    )
    return res.rowcount == 1


async def release_user_slots(session: AsyncSession, jam_id: int, user_id: int) -> int:
    res = await session.execute(
        update(Slot)
        .where(Slot.jam_id == jam_id, Slot.user_id == user_id)
        .values(user_id=None, user_name=None, user_username=None, booked_at=None)
    )
    return res.rowcount


async def reminder_exists(session: AsyncSession, slot_id: int) -> bool:
    res = await session.execute(select(Reminder.id).where(Reminder.slot_id == slot_id))
    return res.scalar_one_or_none() is not None


async def mark_reminder_sent(session: AsyncSession, slot_id: int, sent_at: datetime) -> None:
    session.add(Reminder(slot_id=slot_id, sent_at=sent_at))
    await session.flush()


async def slots_needing_reminders(
    session: AsyncSession,
    now: datetime,
    deadline: datetime,
) -> list[Slot]:
    """Занятые слоты, которым пора отправить напоминание.

    Условие: слот занят, напоминание ещё не отправлено,
    сет ещё не начался (starts_at > now) и до начала осталось <= окно (starts_at <= deadline).
    """
    res = await session.execute(
        select(Slot)
        .outerjoin(Reminder, Reminder.slot_id == Slot.id)
        .where(
            Slot.user_id.is_not(None),
            Reminder.id.is_(None),
            Slot.starts_at > now,
            Slot.starts_at <= deadline,
        )
    )
    return list(res.scalars().all())
