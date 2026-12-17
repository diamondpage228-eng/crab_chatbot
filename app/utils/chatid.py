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
