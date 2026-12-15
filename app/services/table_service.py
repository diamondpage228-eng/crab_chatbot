"""Публикация и обновление таблицы слотов в чате.

Таблица всегда висит ОДНИМ сообщением: при первой публикации — send_message,
далее — edit_message_text по сохранённому jam.message_id.
"""

from __future__ import annotations

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import repository as repo
from app.db.models import Jam
from app.services.table import build_table_keyboard, build_table_text


async def publish_or_update_table(
    session: AsyncSession, bot: Bot, jam: Jam, user_id: int | None = None
) -> bool:
    """Отправляет/обновляет карточку таблицы. True при успехе."""
    text = build_table_text(jam)
    markup = build_table_keyboard(jam, user_id=user_id)

    if jam.message_id is None:
        try:
            msg = await bot.send_message(
                chat_id=jam.chat_id, text=text, reply_markup=markup
            )
        except TelegramRetryAfter as e:
            logger.warning(f"Таблица не опубликована (flood control): {e}")
            return False
        except TelegramAPIError as e:
            logger.error(f"Не удалось опубликовать таблицу: {e}")
            return False
        await repo.set_jam_message(session, jam.id, msg.message_id)
        logger.info(f"Таблица джама {jam.id} опубликована, message_id={msg.message_id}")
        return True

    try:
        await bot.edit_message_text(
            chat_id=jam.chat_id,
            message_id=jam.message_id,
            text=text,
            reply_markup=markup,
        )
        logger.info(
            f"Таблица джама {jam.id} обновлена (edit_message_text): "
            f"{len(markup.inline_keyboard)} рядов, занято "
            f"{sum(1 for s in jam.slots if s.user_id is not None)}/{len(jam.slots)}"
        )
        return True
    except TelegramRetryAfter as e:
        # Флуд-контроль Telegram (edit ~раз в секунду в одном чате):
        # новое сообщение шить нельзя — это только усилит лимит.
        # Бронь в БД уже сохранена; таблицу дорисует следующий апдейт / /refresh.
        logger.warning(f"Таблица не обновлена (flood control): {e}")
        return False
    except TelegramAPIError as e:
        # "message is not modified" — не ошибка, просто содержимое совпадает
        if "message is not modified" in str(e).lower():
            return True
        logger.warning(f"edit_message_text не удался ({e}), публикуем новое сообщение")
        # Сообщение могли удалить в чате — шлём новое и запоминаем id
        try:
            msg = await bot.send_message(
                chat_id=jam.chat_id, text=text, reply_markup=markup
            )
        except TelegramAPIError as e2:
            logger.error(f"Публикация таблицы тоже не удалась: {e2}")
            return False
        await repo.set_jam_message(session, jam.id, msg.message_id)
        return True


async def refresh_active_table(session: AsyncSession, bot: Bot) -> bool:
    jam = await repo.get_active_jam(session)
    if jam is None:
        logger.warning("Нет активного джема для обновления таблицы")
        return False
    return await publish_or_update_table(session, bot, jam)
