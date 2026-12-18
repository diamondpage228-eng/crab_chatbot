"""Админ-хендлеры: /help (список команд), генерация слотов, освобождение, обновление."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message
from loguru import logger

from app.config import get_settings
from app.db import repository as repo
from app.services.booking import admin_release_slot
from app.services.jam_service import describe_next_friday, generate_friday_jam
from app.services.repair import dedupe_user_bookings
from app.services.table import build_table_keyboard, build_table_text
from app.services.table_service import (
    publish_or_update_table,
    republish_table_if_broken,
)

router = Router(name="admin")

ADMIN_HELP_TEXT = (
    "🛠 <b>Админ-команды</b>\n\n"
    "/gen — создать джем на ближайшую пятницу и опубликовать таблицу в чат\n"
    "/gen comment — то же, но таблица комментарием под постом канала\n"
    "/setpost — задать пост для таблицы-комментария (реплаем на пост канала)\n"
    "/refresh — принудительно обновить таблицу (+починка задублированных броней)\n"
    "/sync — заново опубликовать таблицу с кнопками (если в чате видно только текст без кнопок)\n"
    "/slots — список занятых слотов с id (кто, когда, инструмент)\n"
    "/release &lt;slot_id&gt; — освободить конкретный слот\n"
    "/chatid — показать текущий chat_id и подсказать новый после миграции группы\n"
    "🧹 Кнопок освобождения под таблицей нет: админ снимает ЛЮБУЮ запись,\n"
    "    просто кликнув по занятому слоту (@ник) в таблице\n\n"
    "ℹ️ Автогенерация таблицы по расписанию отключена — только вручную через /gen.\n"
    "Напоминания за 2 часа до сета шлются автоматически."
)


def _is_admin(event) -> bool:
    settings = get_settings()
    user = event.from_user
    return user is not None and settings.is_admin(user.id)


@router.message(Command("commands"))
@router.message(Command("adminhelp"))
async def cmd_admin_help(message: Message) -> None:
    """Список админ-команд (отдельно от пользовательского /help)."""
    if not _is_admin(message):
        await message.answer("⛔ Доступ только для админов.")
        return
    await message.answer(ADMIN_HELP_TEXT)


@router.message(Command("chatid"))
async def cmd_chatid(message: Message) -> None:
    """Диагностика chat_id: .env vs БД vs фактический чат сообщения.

    Лечит ситуацию миграции группы в супергруппу (старый id умирает,
    новый имеет формат -100...). Если id в конфиге устарел — команда сама
    чинит chat_id во всех джемах БД и подсказывает значение для .env.
    """
    if not _is_admin(message):
        await message.answer("⛔ Доступ только для админов.")
        return
    from app.config import get_settings
    from app.db.engine import session_scope
    from app.utils.chatid import last_group_chat_id

    settings = get_settings()
    actual = message.chat.id if message.chat else None
    cached = last_group_chat_id()
    lines = [
        "🔎 <b>Диагностика chat_id</b>",
        f"CHAT_ID в .env: <code>{settings.chat_id}</code>",
        f"Чат этого сообщения: <code>{actual}</code>",
        f"Последний групповой чат из апдейтов: <code>{cached}</code>",
    ]
    target = actual if actual is not None and actual < 0 else cached
    async with session_scope() as session:
        db_ids = await repo.list_distinct_jam_chat_ids(session)
        lines.append(f"chat_id джемов в БД: <code>{db_ids or '—'}</code>")
        if target is not None and target in db_ids and len(db_ids) == 1:
            lines.append("✅ База уже с новым id. Проверь CHAT_ID в .env (для /gen).")
        elif target is not None and target != settings.chat_id:
            n = await repo.set_all_jams_chat_id(session, target)
            lines.append(
                f"🔧 Chat_id в БД исправлен на <code>{target}</code> (джемов: {n}).\n"
                f"Обнови CHAT_ID в .env на <code>{target}</code> и перезапусти бота."
            )
        elif target is None:
            lines.append("⚠️ Нет данных о групповом чате — напиши что-нибудь в чат при боте.")
        else:
            lines.append("✅ Всё совпадает, конфликтов нет.")
    await message.answer("\n".join(lines))


@router.message(Command("gen"))
async def cmd_gen(message: Message) -> None:
    """Сгенерировать слоты на ближайшую пятницу и опубликовать таблицу.

    /gen — таблица обычным сообщением в чат (пост для комментариев игнорируется).
    /gen comment (или /gen коммент) — таблица комментарием под последним постом
        канала (id поста берётся из DISCUSSION_POST_ID в .env или
        автоматически из ленты группы; см. /setpost).
    """
    if not _is_admin(message):
        await message.answer("⛔ Доступ только для админов.")
        return
    from app.db.engine import session_scope

    text = (message.text or "")
    parts = text.split(maxsplit=1)
    want_comment = len(parts) > 1 and parts[1].strip().lower() in ("comment", "коммент", "под")

    async with session_scope() as session:
        jam = await generate_friday_jam(session, message.bot)
        if jam is None:
            await message.answer("❌ Не удалось создать джем (см. логи).")
            return
        if want_comment:
            ok = await publish_as_comment(session, message.bot, jam)
            await message.answer(
                "✅ Джем создан, таблица опубликована комментарием под постом."
                if ok
                else "⚠️ Джем создан, но комментарий не удался — публикацию см. в логах/чате."
            )
            return
        await message.answer(
            f"✅ Джем #{jam.id} создан: {describe_next_friday()}\nТаблица опубликована в чат."
        )


async def publish_as_comment(session, bot, jam) -> bool:
    """Опубликовать таблицу активного джама КОММЕНТАРИЕМ под постом канала."""
    from app.services.table import build_table_keyboard, build_table_text
    from app.utils.chatid import last_discussion_message_id
    from app.config import get_settings

    post_id = get_settings().discussion_post_id or last_discussion_message_id()
    if not post_id:
        return False
    from aiogram.types import ReplyParameters

    try:
        msg = await bot.send_message(
            chat_id=jam.chat_id,
            text=build_table_text(jam),
            reply_markup=build_table_keyboard(jam),
            reply_parameters=ReplyParameters(
                message_id=int(post_id),
                comment_to=int(post_id),
                allow_sending_without_reply=False,
            ),
        )
    except TelegramAPIError as e:
        logger.error(f"Публикация таблицы комментарием не удалась: {e}")
        return False
    await repo.set_jam_message(session, jam.id, msg.message_id)
    await session.commit()
    logger.info(
        f"Таблица джама {jam.id} опубликована комментарием к посту {post_id}, "
        f"message_id={msg.message_id}"
    )
    return True


@router.message(Command("setpost"))
async def cmd_setpost(message: Message) -> None:
    """Запомнить пост, под которым публиковать таблицу-комментарий.

    Ответьте /setpost на пост канала в групповом чате (бот увидит id поста
    через forward_origin) — id сохранится до перезапуска; чтобы закрепить
    навсегда, пропишите его в .env как DISCUSSION_POST_ID.
    """
    if not _is_admin(message):
        await message.answer("⛔ Доступ только для админов.")
        return
    from app.utils.chatid import (
        last_discussion_message_id,
        remember_discussion_message,
    )

    # Если команда отправлена реплаем на пост канала — берём id из него
    origin = getattr(message.reply_to_message, "forward_origin", None) if message.reply_to_message else None
    if origin is not None and getattr(origin, "type", None) == "channel":
        fake = type("M", (), {"chat": message.chat, "forward_origin": origin})()
        remember_discussion_message(fake)
    pid = last_discussion_message_id()
    if pid is None:
        await message.answer(
            "🤷 Не вижу id поста. Отправь /setpost реплаем (ответом) на нужный пост канала "
            "в этом чате.\n\nЛибо возьми ссылку вида t.me/c/<...>/POST_ID и пропиши POST_ID "
            "в .env: DISCUSSION_POST_ID=<id>."
        )
        return
    ok = await publish_as_comment_now(message, pid)
    await message.answer(
        f"📌 Пост запомнен: <code>{pid}</code>.\n"
        + ("✅ Таблица перепубликована комментарием под этим постом."
           if ok else "⚠️ Комментарий сейчас опубликовать не удалось (см. логи).")
        + "\nЧтобы не терять настройку после рестарта, добавь в .env:\n"
          f"<code>DISCUSSION_POST_ID={pid}</code>"
    )


async def publish_as_comment_now(message: Message, post_id: int) -> bool:
    from app.db.engine import session_scope
    from app.db import repository as repo

    async with session_scope() as session:
        jam = await repo.get_active_jam(session)
        if jam is None:
            return False
        fresh = await repo.get_jam_with_fresh_slots(session, jam.id)
        return await publish_as_comment(session, message.bot, fresh or jam)


@router.message(Command("refresh"))
async def cmd_refresh(message: Message) -> None:
    """Принудительно обновить таблицу активного джема."""
    if not _is_admin(message):
        await message.answer("⛔ Доступ только для админов.")
        return
    from app.db.engine import session_scope

    async with session_scope() as session:
        jam = await repo.get_active_jam(session)
        if jam is None:
            await message.answer("Активный джем не найден. Сначала /gen")
            return
        # Само-восстановление данных: если из-за старых багов у кого-то
        # несколько слотов в одном джеме — оставляем один, остальные освобождаем.
        removed = await dedupe_user_bookings(session, jam.id)
        fresh = await repo.get_jam_with_fresh_slots(session, jam.id)
        ok = await publish_or_update_table(session, message.bot, fresh or jam, user_id=message.from_user.id if message.from_user else None)
        note = f" Починил {removed} лишних броней." if removed else ""
        await message.answer(("🔄 Таблица обновлена." + note) if ok else ("❌ Не удалось обновить таблицу (смотри логи)."))


@router.message(Command("sync"))
async def cmd_sync(message: Message) -> None:
    """Принудительно перепубликовать таблицу с кнопками в чат."""
    if not _is_admin(message):
        await message.answer("⛔ Доступ только для админов.")
        return
    from app.db.engine import session_scope

    async with session_scope() as session:
        jam = await repo.get_active_jam(session)
        if jam is None:
            await message.answer("Активный джем не найден. Сначала /gen")
            return
        fresh = await repo.get_jam_with_fresh_slots(session, jam.id)
        ok = await publish_or_update_table(
            session,
            message.bot,
            fresh or jam,
            user_id=message.from_user.id if message.from_user else None,
        )
        await message.answer(
            "🔄 Таблица опубликована/обновлена."
            if ok
            else "❌ Не удалось (смотри логи)."
        )


@router.message(Command("release"))
async def cmd_release(message: Message, command: CommandObject) -> None:
    """/release <slot_id> — освободить слот (админ)."""
    if not _is_admin(message):
        await message.answer("⛔ Доступ только для админов.")
        return
    if not command.args or not command.args.strip().isdigit():
        await message.answer("Использование: /release <slot_id>. Список — через /slots")
        return
    slot_id = int(command.args.strip())
    from app.db.engine import session_scope

    async with session_scope() as session:
        result = await admin_release_slot(session, slot_id)
        await message.answer(result.message)
        if result.changed:
            jam = await repo.get_active_jam(session)
            if jam is not None:
                fresh = await repo.get_jam_with_fresh_slots(session, jam.id)
                if fresh is not None:
                    await publish_or_update_table(session, message.bot, fresh)


@router.message(Command("slots"))
async def cmd_slots(message: Message) -> None:
    """Показать занятые слоты с id (для /release)."""
    if not _is_admin(message):
        await message.answer("⛔ Доступ только для админов.")
        return
    from app.db.engine import session_scope

    async with session_scope() as session:
        jam = await repo.get_active_jam(session)
        if jam is None:
            await message.answer("Активного джема нет.")
            return
        lines = [f"Джем #{jam.id}, {jam.starts_at:%d.%m.%Y %H:%M}–{jam.ends_at:%H:%M} МСК"]
        taken = [s for s in jam.slots if s.user_id is not None]
        if not taken:
            lines.append("Занятых слотов нет.")
        for s in sorted(taken, key=lambda x: x.starts_at):
            lines.append(f"id={s.id} · {s.starts_at:%H:%M} · {s.instrument} · {s.user_name}")
        await message.answer("\n".join(lines))


@router.callback_query(F.data.startswith("free:"))
async def cb_free(cb: CallbackQuery) -> None:
    """Легаси-кнопки «🧹 освободить» удалены из таблицы.

    Хендлер оставлен, чтобы старые сообщения с такими кнопками не вызывали
    ошибок; админ снимает любую запись кликом по занятому слоту (cb_taken).
    """
    await cb.answer(
        "Кнопок освобождения больше нет — кликните по занятому слоту в таблице.",
        show_alert=True,
    )
