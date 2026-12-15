"""Пользовательские хендлеры: /start, /help, callback записей."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from loguru import logger

from app.config import get_settings
from app.db import repository as repo
from app.services.booking import book_slot, cancel_slot
from app.services.table_service import publish_or_update_table

router = Router(name="user")


def _display_name(message_or_cb) -> str:
    from_user = message_or_cb.from_user
    if from_user is None:
        return "Аноним"
    full = (from_user.full_name or "").strip()
    return full or from_user.username or str(from_user.id)


HELP_TEXT = (
    "🎶 <b>Бот записи на пятничные джемы</b>\n\n"
    "Джем по пятницам, 20:00–23:00 МСК, сеты по 30 минут.\n"
    "Инструменты: 🎸 гитара, 🥁 барабаны, 🎸 бас, 🎹 клавиши / 🎤 вокал / 🎷 саксофон.\n\n"
    "<b>Как записаться:</b>\n"
    "1️⃣ Дождитесь таблицы слотов в чате (обычно публикуем в среду).\n"
    "2️⃣ Нажмите ➕ под свободным сетом.\n"
    "3️⃣ Отменить — кнопка ❌ под своим сетом (до начала сета).\n\n"
    "✋ Правило: один человек — одна запись за джем.\n"
    "⏰ За 2 часа до вашего сета придёт напоминание в личку."
)


@router.message(Command("start"))
async def cmd_start(message: Message) -> None:
    await message.answer(HELP_TEXT)


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(HELP_TEXT)


@router.message(Command("my"))
async def cmd_my(message: Message, session=None) -> None:
    """Показать свою запись на активный джем (в личке)."""
    from app.db.engine import session_scope

    async for sess in session_scope():
        jam = await repo.get_active_jam(sess)
        if jam is None:
            await message.answer("Сейчас нет активного набора на джем. Ждите таблицу в чате 🙂")
            return
        mine = await repo.get_user_slots_in_jam(sess, jam.id, message.from_user.id)
        if not mine:
            await message.answer(
                f"На джем {jam.starts_at:%d.%m.%Y} вы не записаны. "
                f"Таблица — в чате, жмите ➕ под свободным сетом."
            )
            return
        s = mine[0]
        await message.answer(
            f"Ваш слот: 🕗 {s.starts_at:%d.%m.%Y %H:%M}–{s.ends_at:%H:%M} МСК · {s.instrument}"
        )
        break


@router.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery) -> None:
    await cb.answer()


@router.callback_query(F.data.startswith("taken:"))
async def cb_taken(cb: CallbackQuery) -> None:
    await cb.answer("Этот слот уже занят 😅", show_alert=True)


@router.callback_query(F.data.startswith("book:"))
async def cb_book(cb: CallbackQuery) -> None:
    from sqlalchemy.exc import IntegrityError

    from app.db.engine import session_scope

    slot_id = int(cb.data.split(":", 1)[1])
    user_id = cb.from_user.id if cb.from_user else 0
    user_name = _display_name(cb)

    async for session in session_scope():
        jam = await repo.get_active_jam(session)
        if jam is None:
            await cb.answer("Набор на джем сейчас закрыт.", show_alert=True)
            return
        try:
            result = await book_slot(session, jam, slot_id, user_id, user_name)
        except IntegrityError:
            # Гонка/дубль: уникальный индекс uq_slots_jam_user не дал второй записи
            await session.rollback()
            await cb.answer(
                "✋ У вас уже есть запись на этот джем — вторая невозможна.",
                show_alert=True,
            )
            break
        if result.changed or get_settings().force_table_refresh_on_book:
            fresh = await repo.get_jam_with_fresh_slots(session, jam.id)
            if fresh is not None:
                # user_id передаём, чтобы СВОЙ слот подсветился кнопкой ❌ с ником.
                # publish_or_update_table сам перехватывает flood control (False).
                ok = await publish_or_update_table(session, cb.bot, fresh, user_id=user_id)
                if not ok:
                    logger.warning(
                        f"Таблица после book slot={slot_id} не обновлена "
                        f"(flood/API); message_id={jam.message_id}"
                    )
        await cb.answer(result.message, show_alert=not result.ok)
        break


@router.callback_query(F.data.startswith("cancel:"))
async def cb_cancel(cb: CallbackQuery) -> None:
    from app.db.engine import session_scope

    slot_id = int(cb.data.split(":", 1)[1])
    user_id = cb.from_user.id if cb.from_user else 0

    async for session in session_scope():
        jam = await repo.get_active_jam(session)
        if jam is None:
            await cb.answer("Активный джем не найден.", show_alert=True)
            return
        result = await cancel_slot(session, jam, slot_id, user_id)
        if result.changed or get_settings().force_table_refresh_on_book:
            fresh = await repo.get_jam_with_fresh_slots(session, jam.id)
            if fresh is not None:
                await publish_or_update_table(session, cb.bot, fresh, user_id=user_id)
        await cb.answer(result.message, show_alert=not result.ok)
        break


@router.callback_query(F.data.startswith("free:"))
async def cb_free_from_table(cb: CallbackQuery) -> None:
    """Кнопка 🧹 в таблице (видна всем): освобождает слот.

    Для не-админов безопасно: они могут снять ТОЛЬКО свою запись —
    проверка user_id внутри cancel_slot. Админ может снять любую.
    Это чинит ситуацию «админ записался, а отменить/увидеть ник не может».
    """
    from app.db.engine import session_scope
    from app.services.booking import admin_release_slot

    slot_id = int(cb.data.split(":", 1)[1])
    user_id = cb.from_user.id if cb.from_user else 0
    is_admin = get_settings().is_admin(user_id)

    async for session in session_scope():
        jam = await repo.get_active_jam(session)
        if jam is None:
            await cb.answer("Активный джем не найден.", show_alert=True)
            return
        if is_admin:
            result = await admin_release_slot(session, slot_id)
        else:
            result = await cancel_slot(session, jam, slot_id, user_id)
        fresh = await repo.get_jam_with_fresh_slots(session, jam.id)
        ok = await publish_or_update_table(session, cb.bot, fresh or jam, user_id=user_id)
        if not ok:
            logger.warning(f"Таблица после free slot={slot_id} не обновлена")
        await cb.answer(result.message, show_alert=not result.ok)
        break
