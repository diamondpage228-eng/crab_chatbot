"""Точка входа Telegram-бота записи на джемы.

Запуск: python -m app.main
"""

from __future__ import annotations

import asyncio

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from loguru import logger

from app.config import get_settings
from app.db.engine import dispose_engine, init_db
from app.handlers import admin, user
from app.services.jam_service import schedule_jobs
from app.services.table_service import republish_table_if_broken
from app.utils.logging import setup_logging
from app.utils.telegram_session import build_session


async def main() -> None:
    setup_logging()
    settings = get_settings()

    if not settings.bot_token:
        raise RuntimeError("BOT_TOKEN не задан — скопируйте .env.example в .env и заполните.")
    if not settings.chat_id:
        raise RuntimeError("CHAT_ID не задан — укажите id чата канала для публикации таблицы.")

    await init_db()
    logger.info(f"DB ready: {settings.database_url}")

    # Восстанавливаем id поста для таблиц-комментариев из файла (если нашли его
    # раньше через /setpost или авто-поиск) — до первой публикации при старте.
    from app.utils.findpost import restore_pid_to_cache

    restore_pid_to_cache()

    # Прокси (PROXY_URL) либо прямой IP-фолбэк для api.telegram.org
    # (TELEGRAM_IP_FALLBACK, включён по умолчанию) — см. app/utils/telegram_session.py
    session = build_session(
        settings.proxy_url,
        ip_fallback=settings.telegram_ip_fallback,
        telegram_ips=settings.telegram_ip_list,
    )

    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        session=session,
    )
    dp = Dispatcher()

    # Кэш id группового чата из КАЖДОГО апдейта (нужен для авто-починки после
    # миграции группы в супергруппу). outer_middleware — стабильный API aiogram
    # 3.x; router.update_observer есть только в 3.20+ и на старых версиях ронял
    # бота при импорте (AttributeError -> краш-цикл контейнера).
    from app.utils.chatid import remember_chat_id

    @dp.update.outer_middleware()
    async def cache_group_chat_id(handler, event, data):
        try:
            upd = getattr(event, "update", None) or event
            for attr in ("message", "edited_message", "callback_query"):
                sub = getattr(upd, attr, None)
                if sub is None:
                    continue
                chat = getattr(sub, "chat", None)
                if chat is not None and getattr(chat, "id", None) is not None:
                    remember_chat_id(chat.id)
                # Кэш id поста канала для публикации таблицы комментарием
                from app.utils.chatid import remember_discussion_message

                if attr in ("message", "edited_message"):
                    remember_discussion_message(sub)
                break
        except Exception:
            pass
        return await handler(event, data)

    dp.include_router(admin.router)  # админ-команды раньше пользовательских callback'ов
    dp.include_router(user.router)

    # Планировщик живёт в московской зоне; datetime в БД — naive МСК,
    # поэтому все пороги (slot.starts_at и т.п.) согласованы с этой зоной.
    scheduler = AsyncIOScheduler(timezone="Europe/Moscow")
    schedule_jobs(scheduler, bot)
    scheduler.start()
    logger.info("APScheduler запущен (Europe/Moscow)")

    # Само-восстановление: если таблица в чате потерялась/осталась без кнопок —
    # переопубликуем её при старте бота.
    try:
        from app.db.engine import session_scope

        async with session_scope() as session:
            await republish_table_if_broken(session, bot)
    except Exception as e:  # не роняем старт бота из-за этого
        logger.warning(f"Проверка таблицы при старте не удалась: {e}")

    try:
        await bot.delete_webhook(drop_pending_updates=True)
        logger.info("Бот запущен, polling...")
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        await bot.session.close()
        await dispose_engine()
        logger.info("Бот остановлен")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Exit")
