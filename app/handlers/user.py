"""Пользовательские хендлеры: /start, /help, callback записей."""

from __future__ import annotations

import asyncio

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
    "3️⃣ Отменить — нажмите свой слот ещё раз (кнопка с ником и ×).\n\n"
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
    """Клик по чужому занятому слоту: окошко с инфо и ССЫЛКОЙ на занявшего.

    В alert-окне Telegram ссылки некликабельны, поэтому:
    1) alert с краткой инфой (время, инструмент, ник) — сразу;
    2) временная карточка вместо сообщения с таблицей:
       имя занявшего — кликабельная ссылка на профиль + кнопка «Написать».
       Через несколько секунд таблица возвращается на место.
    """
    from aiogram.exceptions import TelegramAPIError

    from app.db.engine import session_scope
    from app.services.table import taken_slot_alert_text, taken_slot_card_text

    slot_id = int(cb.data.split(":", 1)[1])
    async with session_scope() as session:
        jam = await repo.get_active_jam(session)
        slot = await repo.get_slot(session, slot_id)
        if slot is None or slot.user_id is None:
            await cb.answer("Этот слот уже свободен — успевайте! 😉", show_alert=True)
            return

        viewer_id = cb.from_user.id if cb.from_user else None
        is_mine = viewer_id is not None and slot.user_id == viewer_id

        # Свою запись не показываем как чужую: карточка «Это ваша запись»
        # с кнопкой отмены (без ссылки на себя и без alert-окна).
        if is_mine:
            card_text = taken_slot_card_text(slot, is_mine=True)
            card_markup = build_mine_markup(slot)
        else:
            await cb.answer(taken_slot_alert_text(slot), show_alert=True)
            card_text = taken_slot_card_text(slot)
            card_markup = build_taken_markup(slot)

        # Если это слот активного джема и таблица ещё висит — временно
        # показываем вместо неё карточку со ссылкой на занявшего.
        if jam is None or slot.jam_id != jam.id or jam.message_id is None:
            return
        if cb.message is None or cb.message.message_id != jam.message_id:
            return  # таблица уже обновлена/заменена — не трогаем

        fresh = await repo.get_jam_with_fresh_slots(session, jam.id)
        if fresh is None:
            return
        try:
            await cb.bot.edit_message_text(
                chat_id=fresh.chat_id,
                message_id=fresh.message_id,
                text=card_text,
                reply_markup=card_markup,
            )
        except TelegramAPIError as e:
            logger.warning(f"Карточка занятого слота не показана: {e}")
            return

        # Вернуть таблицу почти сразу (см. _restore_table_later): карточка
        # подменяет общее сообщение таблицы, поэтому держать её долго нельзя.
        viewer_id = cb.from_user.id if cb.from_user else None
        asyncio.create_task(
            _restore_table_later(cb.bot, fresh.chat_id, fresh.message_id, user_id=viewer_id)
        )


async def _restore_table_later(
    bot, chat_id: int, message_id: int, user_id: int | None = None, delay: float = 1.5
) -> None:
    """Вернуть таблицу на место после карточки занятого слота.

    Пауза маленькая (1.5 сек): карточка видна недолго, зато таблица
    НЕ успевает надолго скрыться для остальных участников чата.
    """
    from app.db.engine import session_scope

    try:
        await asyncio.sleep(delay)
        async with session_scope() as session:
            jam = await repo.get_active_jam(session)
            if jam is None or jam.message_id != message_id:
                return  # таблицу уже обновили/заменили — всё хорошо
            fresh = await repo.get_jam_with_fresh_slots(session, jam.id)
            if fresh is not None:
                await publish_or_update_table(session, bot, fresh, user_id=user_id)
    except Exception as e:  # best-effort
        logger.warning(f"Таблица не восстановлена после карточки: {e}")


def build_taken_markup(slot) -> InlineKeyboardMarkup:
    """Кнопки карточки занятого слота: ссылка на личку + назад к таблице."""
    buttons = []
    if slot.user_username:
        uname = slot.user_username.lstrip("@")
        buttons.append(
            InlineKeyboardButton(text=f"💬 Написать @{uname}", url=f"https://t.me/{uname}")
        )
    else:
        buttons.append(
            InlineKeyboardButton(text="ℹ️ Ника нет — напишите в чат", callback_data="noop")
        )
    buttons.append(InlineKeyboardButton(text="⬅️ К таблице", callback_data="back"))
    return InlineKeyboardMarkup(inline_keyboard=[buttons])


def build_mine_markup(slot) -> InlineKeyboardMarkup:
    """Кнопки карточки СВОЕЙ записи: отмена + назад к таблице."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🗑 Отменить мою запись", callback_data=f"cancel:{slot.id}"
                )
            ],
            [InlineKeyboardButton(text="⬅️ К таблице", callback_data="back")],
        ]
    )


@router.callback_query(F.data == "back")
async def cb_back(cb: CallbackQuery) -> None:
    """Вернуть таблицу из карточки занятого слота (досрочно).

    Обязательно передаём user_id того, кто нажал «назад», — иначе его
    собственная запись отрисуется как чужая «✅Ник» и её нельзя будет
    отменить из таблицы.
    """
    from app.db.engine import session_scope

    viewer_id = cb.from_user.id if cb.from_user else None
    async with session_scope() as session:
        jam = await repo.get_active_jam(session)
        if jam is not None and jam.message_id is not None:
            fresh = await repo.get_jam_with_fresh_slots(session, jam.id)
            if fresh is not None:
                await publish_or_update_table(session, cb.bot, fresh, user_id=viewer_id)
    await cb.answer()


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
