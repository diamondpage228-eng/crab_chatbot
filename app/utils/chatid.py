"""Утилиты для id чатов Telegram.

Лечение бага «group chat was upgraded to a supergroup chat»: после миграции
обычной группы в супергруппу её id меняется (например, -5289842937 ->
-1005872480044), и старый id из .env / БД перестаёт работать.
"""

from __future__ import annotations

import re

_MIGRATED_MARKERS = (
    "migrated to a supergroup",
    "upgraded to a supergroup",
)

# Последний виденный id группового чата из входящих апдейтов (глобальный кэш).
_last_group_chat_id: int | None = None
# Последний виденный idDiscussionMessage (для публикации таблиц комментариями).
_last_discussion_msg_id: int | None = None


def remember_chat_id(chat_id: int | None) -> None:
    """Запоминаем id чата из апдейта, если это группа/супергруппа.

    Супергруппы и каналы имеют формат -100xxxxxxxxxx; обычные группы — просто
    отрицательные id (и именно они умирают при миграции).
    """
    global _last_group_chat_id
    if chat_id is not None and chat_id < 0:
        _last_group_chat_id = int(chat_id)


def last_group_chat_id() -> int | None:
    return _last_group_chat_id


def remember_discussion_message(message) -> None:
    """Запоминаем idDiscussionMessage из постов обсуждаемой супергруппы.

    Нужен для публикации таблицы КОММЕНТАРИЕМ под постом: чтобы оставить
    комментарий, Telegram требует (chat_id, message_id) исходного поста канала.
    Когда бот видит в групповом чате сообщение-пересылку поста (forward_origin
    типа CHANNEL_FORWARDED), его forward_origin.message_id — это id поста в
    КАНАЛЕ, а chat.id самой группы — чат обсуждений. Пара (чат, id поста)
    годится для send_message(comment_to=...).
    """
    global _last_discussion_msg_id
    try:
        chat = getattr(message, "chat", None)
        if chat is None or getattr(chat, "id", None) is None or chat.id >= 0:
            return
        origin = getattr(message, "forward_origin", None)
        if origin is None:
            return
        # Только пересланные посты каналов (TYPE_CHANNEL_FORWARDED == 'channel')
        if getattr(origin, "type", None) != "channel":
            return
        mid = getattr(origin, "message_id", None)
        if mid:
            _last_discussion_msg_id = int(mid)
    except Exception:  # noqa: BLE001 — кэш не должен ронять бота
        pass


def last_discussion_message_id() -> int | None:
    return _last_discussion_msg_id


def set_discussion_post(pid: int) -> None:
    """Закрепить id поста канала в кэше (например, после авто-поиска)."""
    global _last_discussion_msg_id
    if pid:
        _last_discussion_msg_id = int(pid)


def link_chat_id_to_channel_chat_id(link_chat_id: int) -> int | None:
    """Из link chat id (обсуждения) сделать id канала формата -100xxxxxxxxxx.

    Ссылки вида t.me/c/<XXXX>/N содержат "link chat id" без знака и без
    префикса 100; реальный id супергрупп/каналов = -(100 * 10**10 + link).
    Возвращает None, если число не похоже на link chat id.
    """
    try:
        n = abs(int(link_chat_id))
    except (TypeError, ValueError):
        return None
    # link chat id у каналов ~ 8..11 цифр; настоящие id начинаются с 100...
    s = str(n)
    if s.startswith("100"):
        return -n
    if len(s) <= 11:
        return -(10_000_000_000 + n)
    return None


def parse_tme_link(url: str | None) -> tuple[int | None, int | None]:
    """Разобрать ссылку на пост Telegram.

    Возвращает (chat_id, message_id) или (None, None).
    Поддерживаются форматы:
      https://t.me/c/1234567890/42          -> (-1001234567890, 42)
      https://t.me/-1001234567890/42        -> (-1001234567890, 42)
      https://t.me/channelname/42           -> ("@channelname", 42) — username
    """
    if not url:
        return (None, None)
    m = re.search(r"t\.me/(?:c/)?([^/?#]+)/(\d+)", url)
    if not m:
        return (None, None)
    chat_part, msg_part = m.group(1), int(m.group(2))
    if chat_part.isdigit():
        cid = int(chat_part)
        if str(cid).startswith("100"):
            return (-cid, msg_part)
        return (link_chat_id_to_channel_chat_id(cid), msg_part)
    return (("@" + chat_part), msg_part)


def is_chat_migrated_error(exc: BaseException) -> bool:
    """True, если ошибка Telegram вызвана миграцией группы в супергруппу."""
    s = str(exc).lower()
    return any(m in s for m in _MIGRATED_MARKERS)


def extract_new_chat_id(exc: BaseException) -> int | None:
    """Достаёт новый id супергруппы из текста ошибки миграции.

    Пример сообщения Telegram:
        The group has been migrated to a supergroup with id -1005872480044
        from -5289842937
    """
    m = re.search(r"migrated to a supergroup with id (-?\d+)", str(exc), re.I)
    return int(m.group(1)) if m else None
