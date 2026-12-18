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
    "/setpost — задать пост для таблицы-комментария: реплаем на пост, "
    "ссылкой /setpost t.me/c/.../N или пусто (авто-поиск последнего поста канала)\n"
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
            try:
                ok = await publish_as_comment(session, message.bot, jam)
            except CommentPublishError as e:
                # Подробное объяснение уже в логах ([comment] ...), показываем админу
                await message.answer(
                    "⚠️ Джем создан, но таблицу комментарием опубликовать не удалось.\n\n"
                    + e.explanation
                    + "\n\nТаблица обычным сообщением не публиковалась. После починки — /gen comment ещё раз."
                )
                return
            await message.answer(
                "✅ Джем создан, таблица опубликована комментарием под постом."
                if ok
                else "⚠️ Джем создан, но комментарий не удался — публикацию см. в логах/чате."
            )
            return
        await message.answer(
            f"✅ Джем #{jam.id} создан: {describe_next_friday()}\nТаблица опубликована в чат."
        )


class CommentPublishError(Exception):
    """Ошибка публикации комментария с готовым человекочитаемым объяснением (HTML)."""

    def __init__(self, explanation: str) -> None:
        super().__init__(explanation)
        self.explanation = explanation


async def _try_send_comment(bot, chat_id: int, text: str, markup, post_id: int):
    """Одна попытка отправить комментарий. Логирует КАЖДУЮ ошибку подробно."""
    from aiogram.types import ReplyParameters
    from app.utils.comment_err import describe_comment_error

    logger.debug(
        f"[comment] send_message: chat_id={chat_id}, comment_to={post_id}, "
        f"text_len={len(text)}"
    )
    try:
        msg = await bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=markup,
            reply_parameters=ReplyParameters(
                message_id=int(post_id),
                comment_to=int(post_id),
                allow_sending_without_reply=False,
            ),
        )
    except TelegramAPIError as e:
        # Полный дамп в логи: тип ошибки, код, description, context
        exc_type = type(e).__name__
        code = getattr(e, "status_code", None)
        method = getattr(e, "method", None)
        ctx = getattr(e, "context", None)  # aiogram: Chat/Message из контекста
        logger.error(
            f"[comment] ОШИБКА Telegram API при отправке комментария:\n"
            f"  exception : {exc_type}\n"
            f"  method    : {method}\n"
            f"  status    : {code}\n"
            f"  chat_id   : {chat_id}\n"
            f"  post_id   : {post_id}\n"
            f"  context   : {ctx!r}\n"
            f"  message   : {e}"
        )
        raise CommentPublishError(
            describe_comment_error(e, chat_id=chat_id, post_id=post_id)
        ) from e
    logger.info(
        f"[comment] Комментарий отправлен: chat_id={chat_id}, post_id={post_id}, "
        f"comment_message_id={msg.message_id}"
    )
    return msg


async def publish_as_comment(session, bot, jam) -> bool:
    """Опубликовать таблицу активного джама КОММЕНТАРИЕМ под постом канала.

    Возвращает True при успехе; при неудаче пишет подробный лог и бросает
    CommentPublishError с человекочитаемым объяснением (ловить вызывающему коду,
    если хочется показать админу причину прямо в чате).
    """
    from app.services.table import build_table_keyboard, build_table_text
    from app.utils.chatid import last_discussion_message_id
    from app.utils.findpost import find_last_channel_post
    from app.config import get_settings

    settings = get_settings()
    env_post = settings.discussion_post_id
    cached_post = last_discussion_message_id()
    post_id = env_post or cached_post
    source = (
        "DISCUSSION_POST_ID=.env"
        if env_post
        else ("кэш (/setpost, авто-поиск или файл)" if cached_post else "нет")
    )
    if not post_id:
        # Авто-поиск: последний пост привязанного канала через linked_chat_id.
        try:
            post_id = await find_last_channel_post(bot, jam.chat_id)
        except Exception as e:  # noqa: BLE001 — поиск не должен ронять публикацию
            logger.warning(f"[comment] Авто-поиск поста упал: {type(e).__name__}: {e}")
        if post_id:
            source = "авто-поиск последнего поста канала"
    logger.info(
        f"[comment] Публикация таблицы джама {jam.id}: chat_id={jam.chat_id}, "
        f"post_id={post_id} (источник: {source})"
    )
    if not post_id:
        logger.error(
            "[comment] Пост для комментария НЕ НАЙДЕН: DISCUSSION_POST_ID пуст в .env, "
            "в кэше ничего нет, авто-поиск по linked_chat_id не сработал "
            "(бот не добавлен в канал?)."
        )
        raise CommentPublishError(
            "🧾 <b>Ошибка комментария</b>\n"
            "<b>Причина:</b> не удалось определить пост, под которым писать "
            "комментарий: ни в .env (<code>DISCUSSION_POST_ID</code>), ни в кэше, "
            "ни авто-поиском последнего поста канала.\n\n"
            "<b>Что делать:</b>\n"
            "1. Добавь бота админом/публикатором в КАНАЛ — тогда он сам найдёт "
            "последний пост (достаточно один раз).\n"
            "2. Либо ответь <code>/setpost</code> (реплаем) на нужный пост канала в группе.\n"
            "3. Либо добавь в .env строку <code>DISCUSSION_POST_ID=&lt;id поста&gt;</code> "
            "и перезапусти бота."
        )
    msg = await _try_send_comment(
        bot, jam.chat_id, build_table_text(jam), build_table_keyboard(jam), post_id
    )
    await repo.set_jam_message(session, jam.id, msg.message_id)
    await session.commit()
    logger.info(
        f"Таблица джама {jam.id} опубликована комментарием к посту {post_id}, "
        f"message_id={msg.message_id}"
    )
    return True


@router.message(Command("setpost"))
async def cmd_setpost(message: Message, command: CommandObject) -> None:
    """Запомнить пост, под которым публиковать таблицу-комментарий.

    Три способа (приоритет сверху вниз):
      /setpost https://t.me/c/1234567890/42 — явная ссылка на пост;
      /setpost реплаем на пост канала       — id возьмётся из forward_origin;
      /setpost (пусто)                      — авто-поиск последнего поста
                                              привязанного канала.
    """
    if not _is_admin(message):
        await message.answer("⛔ Доступ только для админов.")
        return
    from app.utils.chatid import (
        last_discussion_message_id,
        parse_tme_link,
        remember_discussion_message,
        set_discussion_post,
    )
    from app.utils.findpost import find_last_channel_post

    pid = None
    how = ""
    args = (command.args or "").strip() if command else ""
    # 1) аргумент-ссылка t.me/c/.../N
    if args:
        link_chat, link_pid = parse_tme_link(args)
        if link_pid:
            pid, how = int(link_pid), "из ссылки"
    # 2) реплей на пересланный пост канала
    if pid is None:
        origin = getattr(message.reply_to_message, "forward_origin", None) if message.reply_to_message else None
        if origin is not None and getattr(origin, "type", None) == "channel":
            fake = type("M", (), {"chat": message.chat, "forward_origin": origin})()
            remember_discussion_message(fake)
            pid, how = last_discussion_message_id(), "из реплея"
    # 3) авто-поиск последнего поста канала
    if pid is None:
        try:
            pid = await find_last_channel_post(message.bot, message.chat.id)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[comment] /setpost: авто-поиск упал: {type(e).__name__}: {e}")
            pid = None
        if pid:
            how = "авто-поиск (последний пост канала)"
    if pid is None:
        await message.answer(
            "🤷 Не удалось определить пост.\n\n"
            "1. Добавь бота админом/публикатором в КАНАЛ и повтори /setpost — "
            "он сам найдёт последний пост.\n"
            "2. Либо отправь /setpost реплаем (ответом) на нужный пост канала в этом чате.\n"
            "3. Либо пришли ссылку: <code>/setpost https://t.me/c/&lt;chat&gt;/&lt;post_id&gt;</code>\n"
            "4. Либо пропиши в .env: DISCUSSION_POST_ID=&lt;id&gt;."
        )
        return
    set_discussion_post(pid)
    from app.utils.findpost import persist_pid

    persist_pid(pid)
    logger.info(f"[comment] /setpost: пост запомнен pid={pid} ({how}), пробую перепубликовать таблицу")
    try:
        ok = await publish_as_comment_now(message, pid)
        err_text = ""
    except CommentPublishError as e:
        ok = False
        err_text = "\n\n" + e.explanation
    await message.answer(
        f"📌 Пост запомнен: <code>{pid}</code> ({how}).\n"
        + ("✅ Таблица перепубликована комментарием под этим постом."
           if ok else "⚠️ Комментарий сейчас опубликовать не удалось." + err_text)
        + "\nНастройка сохранена в файл (переживает рестарты). В .env можно закрепить: "
          f"<code>DISCUSSION_POST_ID={pid}</code>"
    )


async def publish_as_comment_now(message: Message, post_id: int) -> bool:
    from app.db.engine import session_scope
    from app.db import repository as repo

    async with session_scope() as session:
        jam = await repo.get_active_jam(session)
        if jam is None:
            logger.warning("[comment] /setpost: активного джема нет — нечего публиковать комментарием")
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
