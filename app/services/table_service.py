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
from app.utils.chatid import extract_new_chat_id, is_chat_migrated_error


async def _fix_migrated_chat(session: AsyncSession, jam: Jam, exc: BaseException) -> bool:
    """Группа мигрировала в супергруппу: чиним chat_id на новый.

    Telegram прямо сообщает новый id в тексте ошибки; дополнительно берём его
    из callback'ов (супергруппа всегда -100..., а в ней бот точно состоит).
    Обновляем chat_id у всех джемов и сбрасываем message_id (в супергруппе
    старых сообщений нет — публикуем заново). True, если чат удалось исправить.
    """
    new_id = extract_new_chat_id(exc)
    if new_id is None:
        # Запасной вариант: id чата из последнего апдейта (после миграции все
        # события приходят уже с новым id супергруппы, где бот точно состоит).
        from app.utils.chatid import last_group_chat_id

        new_id = last_group_chat_id()
    if new_id is None or new_id == jam.chat_id:
        return False
    n = await repo.set_all_jams_chat_id(session, new_id)
    await repo.set_jam_message(session, jam.id, None)
    jam.chat_id = new_id
    jam.message_id = None
    logger.warning(
        f"Чат мигрировал в супергруппу: chat_id исправлен на {new_id} "
        f"(обновлено джемов: {n}). Публикуем таблицу заново."
    )
    return True


def _comment_to() -> int | None:
    """id поста канала, под которым публикуем таблицу-комментарий (или None)."""
    from app.config import get_settings
    from app.utils.chatid import last_discussion_message_id

    pid = get_settings().discussion_post_id or last_discussion_message_id()
    if not pid:
        # первый запуск после рестарта: поднимаем из файла (рядом с БД)
        from app.utils.findpost import load_persisted_pid, restore_pid_to_cache

        restore_pid_to_cache()
        pid = last_discussion_message_id()
    return pid


# Ошибки Telegram, означающие «комментарий к этому посту невозможен/не найден».
# Важно: реальный текст ошибки — "message to comment not found" (через пробелы),
# а не "message_to_comment_not_found", поэтому сравниваем нормализованно.
_COMMENT_REJECTED_MARKERS = (
    "messagetocommentnotfound",
    "messagetoeditnotfound",
)


def _is_comment_rejected(exc: BaseException) -> bool:
    s = str(exc).lower().replace("_", "").replace(" ", "")
    return any(m in s for m in _COMMENT_REJECTED_MARKERS)


async def _send_table(
    bot: Bot, chat_id: int, text: str, markup, comment_to: int | None = None
):
    """Отправка таблицы; если задан comment_to — комментарием под постом канала.

    Каждая ошибка комментария подробно логируется с тегом [comment]
    (тип/код/method/chat_id/post_id/context) и сопровождается
    человекочитаемым разбором причины.
    """
    kwargs = {}
    if comment_to:
        # Комментарий под постом канала: reply_parameters.comment_to.
        # ВАЖНО: в aiogram 3.x у ReplyParameters есть allow_sending_without_reply
        # по умолчанию True — с comment_to Telegram вернёт ошибку
        # "message to comment not found", если бот не видит исходный пост.
        # Поэтому отключаем фолбэк явно: тогда ошибка честная, и вызывающий код
        # перехватит её и опубликует таблицу обычным сообщением.
        from aiogram.types import ReplyParameters

        logger.debug(
            f"[comment] send_message(comment_to): chat_id={chat_id}, post_id={comment_to}"
        )
        kwargs["reply_parameters"] = ReplyParameters(
            message_id=int(comment_to),
            comment_to=int(comment_to),
            allow_sending_without_reply=False,
        )
    try:
        return await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup, **kwargs)
    except TelegramAPIError as e:
        if comment_to:
            from app.utils.comment_err import describe_comment_error

            logger.error(
                f"[comment] ОШИБКА отправки комментария (publish_or_update_table):\n"
                f"  exception : {type(e).__name__}\n"
                f"  status    : {getattr(e, 'status_code', None)}\n"
                f"  method    : {getattr(e, 'method', None)}\n"
                f"  chat_id   : {chat_id}\n"
                f"  post_id   : {comment_to}\n"
                f"  context   : {getattr(e, 'context', None)!r}\n"
                f"  message   : {e}"
            )
            logger.warning(f"[comment] Разбор: {describe_comment_error(e, chat_id=chat_id, post_id=comment_to)}")
        raise


async def publish_or_update_table(
    session: AsyncSession, bot: Bot, jam: Jam, user_id: int | None = None
) -> bool:
    """Отправляет/обновляет карточку таблицы. True при успехе.

    Если задан пост для комментариев (DISCUSSION_POST_ID в .env или id поста,
    автоматически запомненный из ленты группы) — таблица публикуется
    КОММЕНТАРИЕМ под этим постом; иначе обычным сообщением в чат.
    """
    text = build_table_text(jam)
    markup = build_table_keyboard(jam, user_id=user_id)
    comment_to = _comment_to()

    if jam.message_id is None:
        try:
            msg = await _send_table(bot, jam.chat_id, text, markup, comment_to)
        except TelegramRetryAfter as e:
            logger.warning(f"Таблица не опубликована (flood control): {e}")
            return False
        except TelegramAPIError as e:
            # Комментарий не приняли (например, в группе отключены комментарии
            # или пост недоступен боту) — один раз пробуем обычным сообщением.
            if comment_to and _is_comment_rejected(e):
                logger.warning(
                    f"[comment] Комментарий отклонён ({e}) — фолбэк: публикую таблицу "
                    f"обычным сообщением в чат"
                )
                try:
                    msg = await _send_table(bot, jam.chat_id, text, markup, None)
                except TelegramAPIError as e2:
                    logger.error(f"Не удалось опубликовать таблицу: {e2}")
                    return False
                await repo.set_jam_message(session, jam.id, msg.message_id)
                return True
            if is_chat_migrated_error(e) and await _fix_migrated_chat(session, jam, e):
                try:
                    msg = await _send_table(bot, jam.chat_id, text, markup, _comment_to())
                except TelegramAPIError as e2:
                    logger.error(f"Публикация в новый чат не удалась: {e2}")
                    return False
                await repo.set_jam_message(session, jam.id, msg.message_id)
                logger.info(
                    f"Таблица джама {jam.id} опубликована в супергруппу, "
                    f"message_id={msg.message_id}"
                )
                return True
            logger.error(f"Не удалось опубликовать таблицу: {e}")
            return False
        await repo.set_jam_message(session, jam.id, msg.message_id)
        logger.info(
            f"Таблица джама {jam.id} опубликована"
            + (f" комментарием к посту {comment_to}" if comment_to else "")
            + f", message_id={msg.message_id}"
        )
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
        # Миграция группы в супергруппу: старый chat_id мертв, но и message_id
        # в новом чате может случайно существовать — чиним id и републикуем.
        if is_chat_migrated_error(e):
            if await _fix_migrated_chat(session, jam, e):
                try:
                    msg = await _send_table(bot, jam.chat_id, text, markup, _comment_to())
                except TelegramAPIError as e2:
                    logger.error(f"Публикация в новый чат не удалась: {e2}")
                    return False
                await repo.set_jam_message(session, jam.id, msg.message_id)
                logger.info(
                    f"Таблица джама {jam.id} опубликована в супергруппу, "
                    f"message_id={msg.message_id}"
                )
                return True
        logger.warning(f"edit_message_text не удался ({e}), публикуем новое сообщение")
        # Сообщение могли удалить в чате — шлём новое и запоминаем id
        try:
            msg = await _send_table(bot, jam.chat_id, text, markup, _comment_to())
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


async def republish_table_if_broken(session: AsyncSession, bot: Bot) -> bool:
    """Само-восстановление таблицы с кнопками.

    Таблица может «потерять» кнопки, если её переслал/пересохранить бот без прав
    на редактирование, сообщение удалили в чате, или id сообщения в БД устарел.
    Проверяем сохранённое сообщение через getChatMessage; если его нет или оно
    без inline-клавиатуры — публикуем НОВОЕ сообщение и запоминаем его id.

    Возвращает True, если таблица в порядке (или успешно восстановлена).
    """
    jam = await repo.get_active_jam(session)
    if jam is None:
        return False  # активного джема просто нет — восстанавливать нечего

    needs_repost = jam.message_id is None
    if not needs_repost:
        # Пробуем getChatMessage; если метода нет в этой версии aiogram —
        # считаем проверку непройденной и просто шлём свежее сообщение.
        getter = getattr(bot, "get_message", None)
        if getter is None:
            logger.info("bot.get_message недоступен — переопубликовываем таблицу")
            needs_repost = True
        else:
            try:
                msg = await getter(chat_id=jam.chat_id, message_id=jam.message_id)
                needs_repost = msg.reply_markup is None
            except TelegramAPIError as e:
                if is_chat_migrated_error(e):
                    await _fix_migrated_chat(session, jam, e)
                logger.warning(
                    f"Сообщение таблицы (id={jam.message_id}) недоступно: {e} — републикуем"
                )
                needs_repost = True

    if not needs_repost:
        return True

    text = build_table_text(jam)
    markup = build_table_keyboard(jam)
    comment_to = _comment_to()
    try:
        new_msg = await _send_table(bot, jam.chat_id, text, markup, comment_to)
    except TelegramAPIError as e:
        if comment_to and _is_comment_rejected(e):
            logger.warning(
                f"[comment] Комментарий отклонён при републикации ({e}) — "
                f"фолбэк: публикую таблицу обычным сообщением в чат"
            )
            try:
                new_msg = await _send_table(bot, jam.chat_id, text, markup, None)
            except TelegramAPIError as e2:
                logger.error(f"Не удалось переопубликовать таблицу: {e2}")
                return False
        else:
            logger.error(f"Не удалось переопубликовать таблицу: {e}")
            return False
    await repo.set_jam_message(session, jam.id, new_msg.message_id)
    await session.commit()
    logger.info(
        f"Таблица джама {jam.id} переопубликована (кнопки были потеряны), "
        f"новый message_id={new_msg.message_id}"
    )
    return True
