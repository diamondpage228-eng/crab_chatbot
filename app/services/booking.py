"""Сервис записей: бизнес-правила джема.

Правила:
- один человек — одна запись за джем;
- защита от двойного бронирования одного слота (атомарный UPDATE);
- нельзя записаться на начавшийся/прошедший сет;
- отменить можно только свою запись (админ — любую).

Время везде naive МСК (app.utils.now.now_msk).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.db import repository as repo
from app.db.models import Jam, Slot
from app.utils.now import now_msk


@dataclass
class BookingResult:
    ok: bool
    message: str
    changed: bool = False  # менялось ли состояние БД (нужно ли обновлять таблицу)


async def book_slot(
    session: AsyncSession,
    jam: Jam,
    slot_id: int,
    user_id: int,
    user_name: str,
    user_username: str | None = None,
) -> BookingResult:
    slot = await repo.get_slot(session, slot_id)
    if slot is None or slot.jam_id != jam.id:
        return BookingResult(False, "❗ Слот не найден или относится к другому джему.")

    now = now_msk()
    if slot.starts_at <= now:
        return BookingResult(False, "❗ Этот сет уже начался или прошёл.")

    # Правило: один человек — одна запись за джем.
    # Проверка идёт ПРЯМЫМ SELECT по таблице (не по кэшированным объектам):
    # try_book_slot/release_slot выполняют bulk-UPDATE, и без этого ORM-объекты
    # в памяти могли бы остаться устаревшими.
    mine = await repo.get_user_slots_in_jam(session, jam.id, user_id)
    if mine:
        s = mine[0]
        return BookingResult(
            False,
            f"✋ Вы уже записаны на этот джем: "
            f"{s.starts_at:%H:%M}–{s.ends_at:%H:%M}, {s.instrument}.\n"
            f"Сначала отмените текущую запись.",
        )

    booked = await repo.try_book_slot(
        session,
        jam_id=jam.id,
        slot_id=slot.id,
        user_id=user_id,
        user_name=user_name,
        booked_at=now,
        user_username=user_username,
    )
    if not booked:
        # Либо слот успели занять, либо у пользователя уже есть запись
        # (проверка NOT EXISTS внутри UPDATE — без гонок).
        mine = await repo.get_user_slots_in_jam(session, jam.id, user_id)
        if mine:
            s = mine[0]
            return BookingResult(
                False,
                f"✋ Вы уже записаны на этот джем: "
                f"{s.starts_at:%H:%M}–{s.ends_at:%H:%M}, {s.instrument}.\n"
                f"Сначала отмените текущую запись.",
            )
        return BookingResult(False, "😔 Увы, этот слот только что заняли. Выберите другой.")

    # Фиксируем бронь СРАЗУ, чтобы уникальный индекс uq_slots_jam_user
    # отработал здесь же (иначе IntegrityError всплыл бы позже, вне контроля).
    await session.flush()

    return BookingResult(
        True,
        f"✅ Вы записаны: {slot.starts_at:%H:%M}–{slot.ends_at:%H:%M}, {slot.instrument}. "
        f"Напомним в личку за 2 часа.",
        changed=True,
    )


async def confirm_pending_booking(
    session: AsyncSession, pb
) -> BookingResult:
    """Запись слота по подтверждённой заявке (см. app.services.pending).

    Все проверки — против свежего состояния БД, а не состояния на момент
    клика «+»: заявка могла лежать в личке сколько угодно.
    """
    slot = await repo.get_slot(session, pb.slot_id)
    if slot is None or slot.jam_id != pb.jam_id:
        return BookingResult(False, "❗ Слот больше не существует.")

    jam = await repo.get_jam_by_id(session, pb.jam_id)
    active = await repo.get_active_jam(session)
    if jam is None or active is None or active.id != pb.jam_id:
        return BookingResult(False, "❗ Набор на этот джем уже закрыт.")

    now = now_msk()
    if slot.starts_at <= now:
        return BookingResult(False, "❗ Этот сет уже начался или прошёл.")
    if slot.user_id is not None:
        return BookingResult(
            False,
            f"😔 Увы, этот слот только что заняли ({slot.user_name}). "
            f"Выберите другой в таблице.",
        )

    mine = await repo.get_user_slots_in_jam(session, pb.jam_id, pb.user_id)
    if mine:
        s = mine[0]
        return BookingResult(
            False,
            f"✋ Вы уже записаны на этот джем: "
            f"{s.starts_at:%H:%M}–{s.ends_at:%H:%M}, {s.instrument}.\n"
            f"Сначала отмените текущую запись.",
        )

    booked = await repo.try_book_slot(
        session,
        jam_id=pb.jam_id,
        slot_id=slot.id,
        user_id=pb.user_id,
        user_name=pb.user_name,
        booked_at=now,
        user_username=pb.user_username,
    )
    if not booked:
        return BookingResult(False, "😔 Увы, этот слот только что заняли. Выберите другой.")
    await session.flush()

    return BookingResult(
        True,
        f"✅ Вы записаны: {slot.starts_at:%H:%M}–{slot.ends_at:%H:%M}, {slot.instrument}. "
        f"Напомним в личку за 2 часа.",
        changed=True,
    )


async def cancel_slot(
    session: AsyncSession,
    jam: Jam,
    slot_id: int,
    user_id: int,
) -> BookingResult:
    slot = await repo.get_slot(session, slot_id)
    if slot is None or slot.jam_id != jam.id:
        return BookingResult(False, "❗ Слот не найден.")
    if slot.user_id != user_id:
        return BookingResult(False, "❗ Отменить можно только собственную запись.")
    if slot.starts_at <= now_msk():
        return BookingResult(
            False,
            "❗ Сет уже начался — отмена невозможна, напишите в чат.",
        )

    await repo.release_slot(session, slot.id)
    return BookingResult(
        True,
        f"↩️ Запись на {slot.starts_at:%H:%M} ({slot.instrument}) отменена.",
        changed=True,
    )


async def admin_release_slot(session: AsyncSession, slot_id: int) -> BookingResult:
    slot = await repo.get_slot(session, slot_id)
    if slot is None:
        return BookingResult(False, "❗ Слот не найден.")
    if slot.user_id is None:
        return BookingResult(False, "ℹ️ Этот слот и так свободен.")
    await repo.release_slot(session, slot.id)
    return BookingResult(
        True,
        f"🧹 Освобождён слот {slot.starts_at:%H:%M} ({slot.instrument}), "
        f"запись: {slot.user_name}",
        changed=True,
    )


def reminder_window(now: datetime | None = None) -> tuple[datetime, datetime]:
    """(now, deadline) для выборки напоминаний: окно за N часов до сета.

    Оба значения — naive МСК.
    """
    from app.config import get_settings

    current = now if now is not None else now_msk()
    hours = get_settings().reminder_before_hours
    return current, current + timedelta(hours=hours)
