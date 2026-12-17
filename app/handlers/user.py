"""Пользовательские хендлеры: /start, /help, callback записей."""

from __future__ import annotations


from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from loguru import logger

from app.config import get_settings
from app.db import repository as repo
from app.services.booking import book_slot, cancel_slot
from app.services.table_service import publish_or_update_table

router = Router(name="user")


async def track_group_chat_id(event) -> None:
    """Кэш id группового чата из любого апдейта.

    Нужен, чтобы пережить миграцию группы в супергруппу: Telegram меняет id
    чата (-5289842937 -> -1005872480044), и по этому кэшу бот сам подставляет
    новый chat_id при публикации таблицы (см. table_service._fix_migrated_chat).
    """
    try:
        from app.utils.chatid import remember_chat_id

        # event может быть Update (observer) или Message/CallbackQuery (хендлер)
        chat = getattr(event, "chat", None)
        if chat is None:
            for inner in ("message", "edited_message", "callback_query"):
                sub = getattr(event, inner, None)
                if sub is not None and getattr(sub, "chat", None) is not None:
                    chat = sub.chat
                    break
        if chat is not None:
            remember_chat_id(chat.id)
    except Exception:  # никогда не роняем обработку апдейтов
        pass


# Регистрация кэша id чата: см. app/main.py (dp.update.outer_middleware).
# Здесь хендлер оставлен как резервный: вызывается из message/cb-хендлеров
# через aiogram middleware, сам ничего не регистрирует (в старых aiogram 3.x
# нет router.update_observer, и декоратор на модульном уровне ронял бота).


def _display_name(message_or_cb) -> str:
    from_user = message_or_cb.from_user
    if from_user is None:
        return "Аноним"
    full = (from_user.full_name or "").strip()
    return full or from_user.username or str(from_user.id)


HELP_TEXT = (
    "🎶 <b>Бот записи на пятничные джемы</b>\n\n"
    "Джем по пятницам, 20:00–23:00 МСК, сеты по 30 минут.\n"
    "Инструменты: гитара, барабаны, бас, клавиши/вокал/саксофон.\n\n"
    "<b>Как записаться:</b>\n"
    "1️⃣ Дождитесь таблицы слотов в чате (её публикует админ командой /gen).\n"
    "2️⃣ Нажмите «+» в свободной ячейке своего инструмента.\n"
    "3️⃣ Отменить — нажмите свой слот ещё раз (кнопка с вашим ником).\n"
    "4️⃣ Клик по чужому слоту — инфо о человеке и ссылка на его профиль.\n\n"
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
async def cmd_my(message: Message) -> None:
    """Показать свою запись на активный джем (в личке)."""
    from app.db.engine import session_scope

    async with session_scope() as sess:
        jam = await repo.get_active_jam(sess)
        if jam is None:
            await message.answer("Сейчас нет активного набора на джем. Ждите таблицу в чате 🙂")
            return
        mine = await repo.get_user_slots_in_jam(sess, jam.id, message.from_user.id)
        if not mine:
            await message.answer(
                f"На джем {jam.starts_at:%d.%m.%Y} вы не записаны. "
                f"Таблица — в чате, жмите «+» в свободной ячейке."
            )
            return
        s = mine[0]
        await message.answer(
            f"Ваш слот: 🕗 {s.starts_at:%d.%m.%Y %H:%M}–{s.ends_at:%H:%M} МСК · {s.instrument}"
        )


@router.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery) -> None:
    await cb.answer()


@router.callback_query(F.data.startswith("taken:"))
async def cb_taken(cb: CallbackQuery) -> None:
    """Клик по занятому слоту. Таблица НЕ подменяется (не мигает).

    - Свой слот: освобождает запись сразу (alert «Отменено», ячейка
      станет «+» при ближайшей перерисовке / после действий других).
    - Чужой слот: ТОЛЬКО alert-окно (видно лишь нажавшему): имя, @ник
      (кликабельное упоминание ведёт в профиль TG), время, инструмент.
      Никаких сообщений в чат.
    """
    from app.db.engine import session_scope
    from app.services.table import taken_slot_alert_text

    slot_id = int(cb.data.split(":", 1)[1])
    user_id = cb.from_user.id if cb.from_user else 0
    is_admin = get_settings().is_admin(user_id)

    async with session_scope() as session:
        jam = await repo.get_active_jam(session)
        slot = await repo.get_slot(session, slot_id)
        if slot is None or slot.user_id is None:
            await cb.answer("Этот слот уже свободен — успевайте! 😉", show_alert=True)
            return

        # ── Свой слот → освободить сразу, без карточек и мигания ──
        if slot.user_id == user_id:
            result = await cancel_slot(session, jam, slot_id, user_id)
            if result.changed:
                fresh = await repo.get_jam_with_fresh_slots(session, jam.id)
                if fresh is not None:
                    await session.commit()
                    await publish_or_update_table(session, cb.bot, fresh)
            await cb.answer(result.message, show_alert=True)
            return

        # ── Чужой слот, админ → подтверждение снятия (таблица не трогается) ──
        if is_admin:
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="🗑 Да, освободить слот",
                    callback_data=f"confirmfree:{slot_id}",
                ),
                InlineKeyboardButton(text="↩️ Отмена", callback_data="noop"),
            ]])
            info = taken_slot_alert_text(slot)
            await cb.message.answer(
                f"⚠️ <b>Подтвердите освобождение</b>\n\n{info}\n\n"
                "Снять эту запись? Слот станет свободным.",
                reply_markup=kb,
            )
            await cb.answer("Нужно подтвердить действие 👇")
            return

        # ── Чужой слот → только alert (видно лишь нажавшему) ──
        await cb.answer(taken_slot_alert_text(slot), show_alert=True)


@router.callback_query(F.data.startswith("confirmfree:"))
async def cb_confirm_free(cb: CallbackQuery) -> None:
    """Админ подтвердил снятие чужой записи."""
    from app.db.engine import session_scope
    from app.services.booking import admin_release_slot

    slot_id = int(cb.data.split(":", 1)[1])
    user_id = cb.from_user.id if cb.from_user else 0
    if not get_settings().is_admin(user_id):
        await cb.answer("Это действие только для админа.", show_alert=True)
        return

    async with session_scope() as session:
        jam = await repo.get_active_jam(session)
        result = await admin_release_slot(session, slot_id)
        if result.changed and jam is not None:
            fresh = await repo.get_jam_with_fresh_slots(session, jam.id)
            if fresh is not None:
                await session.commit()
                await publish_or_update_table(session, cb.bot, fresh)
        # Убираем кнопки из сообщения подтверждения, чтобы не жалли повторно
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await cb.answer(result.message, show_alert=True)


@router.callback_query(F.data.startswith("book:"))
async def cb_book(cb: CallbackQuery) -> None:
    from sqlalchemy.exc import IntegrityError

    from app.db.engine import session_scope

    slot_id = int(cb.data.split(":", 1)[1])
    user_id = cb.from_user.id if cb.from_user else 0
    user_name = _display_name(cb)
    # @ник занявшего — для ссылки «написать» в окне по чужому слоту
    user_username = cb.from_user.username if cb.from_user else None

    async with session_scope() as session:
        jam = await repo.get_active_jam(session)
        if jam is None:
            await cb.answer("Набор на джем сейчас закрыт.", show_alert=True)
            return
        try:
            result = await book_slot(
                session, jam, slot_id, user_id, user_name, user_username=user_username
            )
        except IntegrityError:
            # Гонка/дубль: уникальный индекс uq_slots_jam_user не дал второй записи
            await session.rollback()
            await cb.answer(
                "✋ У вас уже есть запись на этот джем — вторая невозможна.",
                show_alert=True,
            )
            return
        if result.changed:
            fresh = await repo.get_jam_with_fresh_slots(session, jam.id)
            if fresh is not None:
                # commit ДО редактирования сообщения: если editMessageText
                # упадёт (flood control), бронь всё равно сохранится,
                # а таблицу дорисует следующий апдейт или /refresh.
                await session.commit()
                ok = await publish_or_update_table(session, cb.bot, fresh, user_id=user_id)
                if not ok:
                    logger.warning(
                        f"Таблица после book slot={slot_id} не обновлена "
                        f"(flood/API); message_id={jam.message_id}"
                    )
        await cb.answer(result.message, show_alert=not result.ok)


@router.callback_query(F.data.startswith("cancel:"))
async def cb_cancel(cb: CallbackQuery) -> None:
    from app.db.engine import session_scope

    slot_id = int(cb.data.split(":", 1)[1])
    user_id = cb.from_user.id if cb.from_user else 0

    async with session_scope() as session:
        jam = await repo.get_active_jam(session)
        if jam is None:
            await cb.answer("Активный джем не найден.", show_alert=True)
            return
        result = await cancel_slot(session, jam, slot_id, user_id)
        if result.changed:
            fresh = await repo.get_jam_with_fresh_slots(session, jam.id)
            if fresh is not None:
                await session.commit()
                await publish_or_update_table(session, cb.bot, fresh, user_id=user_id)
        await cb.answer(result.message, show_alert=not result.ok)


@router.callback_query(F.data.startswith("free:"))
async def cb_free_from_table(cb: CallbackQuery) -> None:
    """Кнопка освобождения в таблице.

    Не-админы могут снять ТОЛЬКО свою запись (проверка внутри cancel_slot),
    админ — любую.
    """
    from app.db.engine import session_scope
    from app.services.booking import admin_release_slot

    slot_id = int(cb.data.split(":", 1)[1])
    user_id = cb.from_user.id if cb.from_user else 0
    is_admin = get_settings().is_admin(user_id)

    async with session_scope() as session:
        jam = await repo.get_active_jam(session)
        if jam is None:
            await cb.answer("Активный джем не найден.", show_alert=True)
            return
        if is_admin:
            result = await admin_release_slot(session, slot_id)
        else:
            result = await cancel_slot(session, jam, slot_id, user_id)
        if result.changed:
            fresh = await repo.get_jam_with_fresh_slots(session, jam.id)
            if fresh is not None:
                await session.commit()
                await publish_or_update_table(session, cb.bot, fresh, user_id=user_id)
        await cb.answer(result.message, show_alert=not result.ok)
