"""Авто-поиск id последнего поста канала для публикации таблицы комментарием.

Проблема: чтобы оставить комментарий под постом канала, боту нужны
(chat_id группы обсуждений, message_id поста в КАНАЛЕ). id поста нигде не
лежит "готовым", поэтому пробуем достать его несколькими способами — от
самого надёжного к запасным:

1. chat.linked_chat_id группового чата + get_messages(-link, -1) —
   прямой API-запрос к последнему сообщению канала. Работает всегда, если
   бот добавлен в канал (админ/публикатор).
2. t.me/c/<link>/<N> из text_entities / forwarded_replies командных
   сообщений (например, "/setpost https://t.me/c/1234567890/42").
3. Кэш ленты: forward_origin.id у пересланных постов в группе
   (app.utils.chatid.remember_discussion_message).

Результат (найденный pid) кешируется глобально и переживает рестарты через
файл данных (jam_data.json рядом с БД), чтобы после docker restart не
требовался повторный поиск.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from aiogram import Bot
from loguru import logger

from app.config import get_settings
from app.utils.chatid import (
    last_discussion_message_id,
    link_chat_id_to_channel_chat_id,
    parse_tme_link,
    set_discussion_post,
)

# Сообщение не должно быть старше этого срока (секунд). Защита от случая,
# когда в канале годами висит старый закреп/пост: комментить будем самый
# свежий пост, а последний по id — почти всегда он и есть.
_MAX_POST_AGE_SEC = 120 * 86400

_FILENAME = "jam_data.json"


def _data_file() -> Path:
    """Файл персистентного кеша настроек рядом с базой данных."""
    url = get_settings().database_url or ""
    m = re.search(r"sqlite[^:]*:///*(.+)", url)
    if m and m.group(1):
        return Path(m.group(1)).parent / _FILENAME
    return Path(_FILENAME)


def load_persisted_pid() -> int | None:
    try:
        data = json.loads(_data_file().read_text(encoding="utf-8"))
        pid = data.get("discussion_post_id")
        return int(pid) if pid else None
    except FileNotFoundError:
        return None
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[comment] Не удалось прочитать кеш поста из файла: {e}")
        return None


def persist_pid(pid: int) -> None:
    try:
        f = _data_file()
        data = {}
        if f.exists():
            data = json.loads(f.read_text(encoding="utf-8") or "{}")
        data["discussion_post_id"] = int(pid)
        f.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info(f"[comment] id поста {pid} сохранён в {f}")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[comment] Не удалось сохранить кеш поста в файл: {e}")


def restore_pid_to_cache() -> None:
    """Вызывается при старте бота: восстанавливаем pid из файла в RAM-кеш."""
    pid = load_persisted_pid()
    if pid:
        set_discussion_post(pid)
        logger.info(f"[comment] Восстановлен id поста из файла: {pid}")


def _is_fresh(message) -> bool:
    try:
        from datetime import datetime, timezone

        d = getattr(message, "date", None)
        if d is None:
            return True  # нет даты — не блокируем, дальше решит Telegram
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - d).total_seconds()
        return age <= _MAX_POST_AGE_SEC
    except Exception:  # noqa: BLE001
        return True


async def find_last_channel_post(bot: Bot, group_chat_id: int) -> int | None:
    """Найти id последнего поста канала, привязанного к группе обсуждений.

    Возвращает pid (и кеширует его + пишет в файл) либо None, если найти не
    удалось (канал не привязан / бот не добавлен в канал / сеть).
    """
    # --- способ 1: linked_chat_id + чтение последнего сообщения канала ---
    try:
        chat = await bot.get_chat(group_chat_id)
        link = getattr(chat, "linked_chat_id", None)
        channel_id = link_chat_id_to_channel_chat_id(link) if link else None
        logger.info(
            f"[comment] Авто-поиск поста: linked_chat_id={link} -> канал {channel_id}"
        )
        if channel_id:
            # В aiogram 3.x метод get_messages доступен через Chat对象, а не Bot
            # Правильный вызов: chat.get_messages(limit=1) или bot.chat.get_messages
            from aiogram.types import Chat
            
            channel_chat = Chat(id=channel_id, type="channel")
            msgs = await channel_chat.get_messages(bot, limit=1)
            msg = msgs[0] if msgs else None
            if msg is not None and _is_fresh(msg):
                pid = int(msg.message_id)
                set_discussion_post(pid)
                persist_pid(pid)
                logger.info(f"[comment] Найден последний пост канала: pid={pid}")
                return pid
            if msg is not None:
                logger.warning(
                    "[comment] Последний пост канала слишком старый "
                    f"(date={getattr(msg, 'date', None)}), игнорируем"
                )
    except Exception as e:  # noqa: BLE001
        logger.warning(
            f"[comment] Авто-поиск через linked_chat_id не удался ({type(e).__name__}): {e}. "
            "Частая причина: бот не добавлен в канал админом или ошибка API."
        )

    # --- способ 2: ссылка t.me/c/... в тексте команды ---
    # (вызывающий хендлер сам парсит аргументы и вызывает parse_tme_link;
    # здесь только применяем уже распознанное значение)

    # --- способ 3: кэш ленты (пересланные посты) ---
    cached = last_discussion_message_id()
    if cached:
        logger.info(f"[comment] Использую id поста из кэша ленты: {cached}")
        persist_pid(cached)
    return cached


def extract_pid_from_text(text: str | None) -> int | None:
    """Достать pid из ссылки t.me/c/.../N в тексте сообщения (если есть)."""
    chat_id, pid = parse_tme_link(text or "")
    return pid if isinstance(chat_id, int) or isinstance(chat_id, str) else None
