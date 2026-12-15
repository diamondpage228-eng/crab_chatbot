"""Генерация слотов на ближайшую пятницу + публикация таблицы."""

from __future__ import annotations

from datetime import timedelta

from aiogram import Bot
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import repository as repo
from app.db.models import Jam
from app.services.jam_time import INSTRUMENTS, build_slot_times, next_friday
from app.services.table_service import publish_or_update_table
from app.utils.now import now_msk


async def generate_friday_jam(session: AsyncSession, bot: Bot) -> Jam | None:
    """Создаёт джем на ближайшую пятницу 20:00–23:00 МСК, сеты по 30 мин,
    все инструменты; деактивирует прежние; публикует таблицу в чат."""
    settings = get_settings()
    now = now_msk()
    day = next_friday(now, weekday=settings.jam_weekday)
    times = build_slot_times(
        day,
        start_hour=settings.jam_start_hour,
        end_hour=settings.jam_end_hour,
        slot_minutes=settings.slot_minutes,
    )
    if not times:
        logger.error("Не удалось нарезать слоты — проверьте настройки времени джема")
        return None

    starts_at, _ = times[0]
    _, ends_at = times[-1]

    jam = await repo.create_jam(
        session, starts_at=starts_at, ends_at=ends_at, chat_id=settings.chat_id
    )
    slots = await repo.create_slots(session, jam.id, times, INSTRUMENTS)
    await repo.deactivate_other_jams(session, keep_jam_id=jam.id)
    await session.commit()

    logger.info(f"Создан джем {jam.id}: {starts_at} — {ends_at}, слотов: {len(slots)}")
    # Перечитываем джем со слотами отдельным SELECT (selectinload):
    # любое присваивание/обращение к jam.slots вне зелёного контекста
    # вызывает lazy IO и MissingGreenlet.
    fresh = await repo.get_jam_by_id(session, jam.id)
    await publish_or_update_table(session, bot, fresh or jam)
    await set_message_and_commit(session, bot, jam)
    return jam


async def set_message_and_commit(session: AsyncSession, bot: Bot, jam: Jam) -> None:
    """Резервная точка: id сообщения уже сохранён в publish_or_update_table, коммитим."""
    await session.commit()


def schedule_jobs(scheduler, bot: Bot) -> None:
    """Регулярные задачи планировщика (timezone уже Europe/Moscow):

    - каждую среду 12:00 МСК — автогенерация слотов на пятницу;
    - каждые 5 минут — проверка напоминаний (за N часов до сета).
    """
    from apscheduler.triggers.cron import CronTrigger
    from apscheduler.triggers.interval import IntervalTrigger

    from app.services.reminders import check_and_send_reminders

    async def auto_generate() -> None:
        from app.db.engine import session_scope

        logger.info("cron: автогенерация джема на пятницу")
        async for session in session_scope():
            await generate_friday_jam(session, bot)
            break  # session_scope сам коммитит/закрывает по выходе

    scheduler.add_job(
        auto_generate,
        CronTrigger(day_of_week="wed", hour=12, minute=0),
        id="auto_generate_jam",
        replace_existing=True,
        misfire_grace_time=6 * 3600,
    )
    scheduler.add_job(
        lambda: _run_with_session(check_and_send_reminders, bot),
        IntervalTrigger(minutes=5),
        id="reminders_tick",
        replace_existing=True,
        misfire_grace_time=300,
    )


async def _run_with_session(fn, bot: Bot) -> None:
    from app.db.engine import session_scope

    async for session in session_scope():
        await fn(session, bot)
        break


# Хелпер для теста/админ-команды: дата следующего джема человекомочитаемо
def describe_next_friday() -> str:
    settings = get_settings()
    day = next_friday(now_msk(), weekday=settings.jam_weekday)
    start = day.replace(hour=settings.jam_start_hour)
    end = day.replace(hour=settings.jam_end_hour)
    n_slots = int((end - start) / timedelta(minutes=settings.slot_minutes))
    return f"{start:%d.%m.%Y %H:%M}–{end:%H:%M} МСК, {n_slots} сетов × {len(INSTRUMENTS)} инстр."
