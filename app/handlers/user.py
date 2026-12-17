"""Пользовательские хендлеры: /start, /help, callback записей."""

from __future__ import annotations


from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from loguru import logger

from app.config import get_settings
from app.db import repository as repo
from app.services.booking import cancel_slot
from app.services.table_service import publish_or_update_table
from app.utils.now import now_msk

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
    "2️⃣ Нажмите «+» в свободной ячейке — бот пришлёт подтверждение в личку.\n"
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


def _dm_card_markup(slot_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="🗑 Отменить запись",
            callback_data=f"dmcancel:{slot_id}",
        )],
        [InlineKeyboardButton(text="OK", callback_data="noop")],
    ])


async def _send_dm_card(bot, user_id: int, slot, *, header: str) -> bool:
    """Отправить приватную карточку слота пользователю. True, если дошло."""
    from aiogram.exceptions import TelegramAPIError
    from app.services.table import taken_slot_alert_text

    text = f"{header}\n\n{taken_slot_alert_text(slot)}"
    try:
        await bot.send_message(
            user_id, text, reply_markup=_dm_card_markup(slot.id)
        )
        return True
    except TelegramAPIError:
        # Лички нет / бот заблокирован — молча возвращаем False
        return False


@router.callback_query(F.data.startswith("taken:"))
async def cb_taken(cb: CallbackQuery) -> None:
    """Клик по занятому слоту. Таблица в чате НЕ подменяется (не мигает).

    - Свой слот: бот шлёт ЛИЧНОЕ сообщение с инфо о записи и кнопкой
      «🗑 Отменить запись». Если лички нет — отмена прямо из таблицы + alert.
    - Чужой слот, обычный юзер: ТОЛЬКО alert (видно лишь нажавшему).
    - Чужой слот, админ: ЛИЧНОЕ сообщение с инфо и кнопкой освобождения.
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

        # ── Свой слот → карточка в личку с кнопкой отмены ──
        if slot.user_id == user_id:
            sent = await _send_dm_card(
                cb.bot, user_id, slot, header="📝 <b>Ваша запись</b>"
            )
            if sent:
                await cb.answer("Информация о вашей записи — в личных сообщениях 👇")
                return
            # Лички нет — освобождаем прямо из таблицы (как раньше)
            result = await cancel_slot(session, jam, slot_id, user_id)
            if result.changed:
                fresh = await repo.get_jam_with_fresh_slots(session, jam.id)
                if fresh is not None:
                    await session.commit()
                    await publish_or_update_table(session, cb.bot, fresh)
            await cb.answer(result.message, show_alert=True)
            return

        # ── Чужой слот, админ → карточка в личку с кнопкой освобождения ──
        if is_admin:
            sent = await _send_dm_card(
                cb.bot, user_id, slot,
                header="🛠 <b>Чужая запись</b> · вы админ",
            )
            if sent:
                await cb.answer("Карточка слота отправлена вам в личку 👇")
                return
            await cb.answer(
                "Не могу написать вам в личку (бот заблокирован?). "
                "Освободить слот можно командой /release.",
                show_alert=True,
            )
            return

        # ── Чужой слот → только alert (видно лишь нажавшему) ──
        await cb.answer(taken_slot_alert_text(slot), show_alert=True)


@router.callback_query(F.data.startswith("dmcancel:"))
async def cb_dm_cancel(cb: CallbackQuery) -> None:
    """Отмена/освобождение слота кнопкой из личной карточки.

    Обычный юзер может снять только свою запись; админ — любую.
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
        slot = await repo.get_slot(session, slot_id)
        if slot is None or slot.user_id is None:
            await cb.answer("Этот слот уже свободен.", show_alert=True)
            return
        if is_admin:
            result = await admin_release_slot(session, slot_id)
        elif slot.user_id == user_id:
            result = await cancel_slot(session, jam, slot_id, user_id)
        else:
            await cb.answer("Это чужая запись — снять её может только админ.",
                            show_alert=True)
            return

        if result.changed:
            fresh = await repo.get_jam_with_fresh_slots(session, jam.id)
            if fresh is not None:
                await session.commit()
                await publish_or_update_table(session, cb.bot, fresh)
            # Карточка больше не нужна: убираем кнопки, помечаем текст
            try:
                await cb.message.edit_reply_markup(reply_markup=None)
                await cb.message.answer("✅ Готово, слот освобождён.")
            except Exception:
                pass
        await cb.answer(result.message, show_alert=True)


@router.callback_query(F.data.startswith("book:"))
async def cb_book(cb: CallbackQuery) -> None:
    """Клик по «+» в таблице: слот НЕ бронируется сразу.

    Создаётся одноразовая заявка (см. app.services.pending), и автору клика
    приходит ЛИЧНОЕ сообщение с деталями и кнопкой «✅ Подтвердить запись».
    Это защита от автозахвата ботами и от устаревших снимков таблицы:
    запись появляется только после явного подтверждения, а на момент
    подтверждения состояние проверяется заново против свежей БД.
    """
    from aiogram.exceptions import TelegramAPIError

    from app.db.engine import session_scope
    from app.services import pending
    from app.services.table import slot_card_text

    slot_id = int(cb.data.split(":", 1)[1])
    user_id = cb.from_user.id if cb.from_user else 0
    user_name = _display_name(cb)
    user_username = cb.from_user.username if cb.from_user else None

    async with session_scope() as session:
        jam = await repo.get_active_jam(session)
        if jam is None:
            await cb.answer("Набор на джем сейчас закрыт.", show_alert=True)
            return
        slot = await repo.get_slot(session, slot_id)
        if slot is None or slot.jam_id != jam.id:
            await cb.answer("❗ Слот не найден — обновите таблицу (/refresh).",
                            show_alert=True)
            return
        if slot.user_id is not None:
            # Кто-то успел занять слот до нашего клика — таблица устарела
            await cb.answer(
                f"😔 Этот слот уже занят: {slot.user_name}, "
                f"{slot.starts_at:%H:%M}, {slot.instrument}. Выберите другой.",
                show_alert=True,
            )
            return
        if slot.starts_at <= now_msk():
            await cb.answer("❗ Этот сет уже начался или прошёл.", show_alert=True)
            return
        mine = await repo.get_user_slots_in_jam(session, jam.id, user_id)
        if mine:
            s = mine[0]
            await cb.answer(
                f"✋ Вы уже записаны на этот джем: "
                f"{s.starts_at:%H:%M}–{s.ends_at:%H:%M}, {s.instrument}.\n"
                f"Сначала отмените текущую запись (клик по своему слоту).",
                show_alert=True,
            )
            return

        pb = pending.create(
            slot_id=slot.id,
            jam_id=jam.id,
            user_id=user_id,
            user_name=user_name,
            user_username=user_username,
        )

    # Карточка заявки — в личку (никто её не перехватит и не подтвердит за нас)
    try:
        await cb.bot.send_message(
            user_id,
            slot_card_text(slot) + "\n\n"
            "⏳ Заявка действует <b>5 минут</b> и сгорит, если не подтвердить.",
            reply_markup=_confirm_markup(pb.token),
        )
    except TelegramAPIError:
        await cb.answer(
            "Бот не может написать вам в личку — откройте чат с ботом и "
            "нажмите /start, затем повторите попытку.",
            show_alert=True,
        )
        return

    await cb.answer("Проверьте личные сообщения 👆 Нажмите «Подтвердить запись»")


def _confirm_markup(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Подтвердить запись",
                              callback_data=f"confirm:{token}")],
        [InlineKeyboardButton(text="✖️ Отмена", callback_data="noop")],
    ])


@router.callback_query(F.data.startswith("confirm:"))
async def cb_confirm_booking(cb: CallbackQuery) -> None:
    """Кнопка «Подтвердить запись» из личной карточки заявки."""
    from sqlalchemy.exc import IntegrityError

    from app.db.engine import session_scope
    from app.services import pending
    from app.services.booking import confirm_pending_booking

    token = cb.data.split(":", 1)[1]
    user_id = cb.from_user.id if cb.from_user else 0

    # Атомарно забираем заявку: повторный клик вернёт None, чужой токен — тоже.
    pb = pending.consume(token)
    if pb is None:
        await cb.answer(
            "⌛ Эта заявка уже недействительна (подтверждена, отменена или "
            "истекли 5 минут). Нажмите «+» в таблице заново.",
            show_alert=True,
        )
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return
    if pb.user_id != user_id:
        await cb.answer("❗ Это не ваша заявка.", show_alert=True)
        return

    try:
        async with session_scope() as session:
            result = await confirm_pending_booking(session, pb)
            if result.changed:
                fresh = await repo.get_jam_with_fresh_slots(session, pb.jam_id)
                if fresh is not None:
                    await session.commit()
                    await publish_or_update_table(session, cb.bot, fresh)
    except IntegrityError:
        result = None  # гонка: uq_slots_jam_user не дал вторую запись
    finally:
        pass

    # Кнопки карточки снимаем в любом случае — заявка израсходована
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    if result is None:
        await cb.answer(
            "✋ У вас уже есть запись на этот джем — вторая невозможна.",
            show_alert=True,
        )
        return
    await cb.answer(result.message, show_alert=True)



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
