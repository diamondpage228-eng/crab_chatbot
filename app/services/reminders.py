"""Напоминания в личку за N часов (по умолчанию 2) до сета.

Механика: APScheduler каждые 5 минут вызывает check_and_send_reminders().
Таблица reminders гарантирует однократность отправки на слот.
Время — naive МСК, планировщик живёт в Europe/Moscow.
"""

from __future__ import annotations

from aiogram import Bot
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import repository as repo
from app.services.booking import reminder_window
from app.utils.now import now_msk


async def check_and_send_reminders(session: AsyncSession, bot: Bot) -> int:
    """Шлёт напоминания всем занятым слотам в окне [now, now+2ч). Возвращает число отправленных."""
    now, deadline = reminder_window(now_msk())
    slots = await repo.slots_needing_reminders(session, now=now, deadline=deadline)
    sent = 0
    for slot in slots:
        if slot.user_id is None:  # защита на всякий случай
            continue
        text = (
            f"⏰ Напоминание: ваш сет через 2 часа!\n"
            f"🎶 Джем {slot.starts_at:%d.%m.%Y} (пятница)\n"
            f"🕗 {slot.starts_at:%H:%M}–{slot.ends_at:%H:%M} МСК · {slot.instrument}\n"
            f"Приходите пораньше настроиться 🎸"
        )
        try:
            await bot.send_message(chat_id=slot.user_id, text=text)
        except Exception as e:  # пользователь мог заблокировать бота
            logger.warning(f"Не удалось отправить напоминание user={slot.user_id}: {e}")
        # Отмечаем отправленным в любом случае, чтобы не долбить заблокировавшего
        await repo.mark_reminder_sent(session, slot.id, sent_at=now_msk())
        sent += 1
    if sent:
        await session.commit()
        logger.info(f"Отправлено напоминаний: {sent}")
    return sent
