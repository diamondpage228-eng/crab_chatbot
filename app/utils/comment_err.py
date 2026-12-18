"""Человеческая диагностика ошибок публикации таблицы КОММЕНТАРИЕМ под постом.

Проблема: Telegram возвращает для comment_to довольно однообразные ошибки
(в основном "message to comment not found"), а причин у них много. Этот модуль
разбирает текст исключения и выдаёт:

1) понятное описание вероятной причины,
2) конкретный чек-лист действий для админа.

Никаких сетевых вызовов — только разбор текста ошибки + контекст (chat_id,
post_id), который передаёт вызывающий код.
"""

from __future__ import annotations

import re


def describe_comment_error(exc: BaseException, *, chat_id: int | None, post_id: int | None) -> str:
    """Возвращает многострочный HTML-текст с причиной и инструкцией."""
    s = str(exc)
    low = s.lower()

    # --- классификация ---------------------------------------------------
    if "migrated" in low or "upgraded to a supergroup" in low:
        m = re.search(r"(?:to a supergroup with id|migrated to a supergroup with id)\s*(-?\d+)", s, re.I)
        hint = f" Новый id группы: <code>{m.group(1)}</code>." if m else ""
        reason = (
            "Группа мигрировала в супергруппу — сохранённый chat_id больше не живой." + hint
        )
        steps = [
            "Отправь /chatid — бот сам починит chat_id в БД",
            "Обнови CHAT_ID в .env и перезапусти бота",
            "Повтори /gen comment",
        ]
    elif "message to comment not found" in low or "message_tocomment_not_found" in low.replace(" ", ""):
        reason = (
            "Telegram не видит пост, к которому привязан комментарий. "
            "Чаще всего это НЕ про «пост удалён», а про то, что бот не может "
            "получить само сообщение поста."
        )
        steps = [
            f"Проверь, что пост <code>{post_id or '?'}</code> существует в КАНАЛЕ (не в группе). "
            "Ссылка вида t.me/c/<internal>/<post_id> или t.me/<канал>/<post_id>",
            "Бот обязан быть админом КАНАЛА (или участником группы обсуждений с правом "
            "view_messages) — иначе getMessages по посту канала недоступен.",
            "Если канал приватный: убедись, что группа подключена к каналу как обсуждение "
            "(Channel → Discussion), и отправь /setpost реплаем на нужный пост заново.",
            "Убедись, что CHAT_ID указывает на ГРУППУ обсуждений (-100...), а не на канал: "
            "комментарии шлются в чат группы, но message_id берётся из канала.",
            "Если пост был переслан в группу, а оригинал в канале удален/перемещен — "
            "используй /setpost на актуальном посте.",
            "Крайний случай: комментарии могут быть отключены в настройках группы "
            "(Group → Comments) — включи их.",
        ]
    elif "chat not found" in low:
        reason = "Бот не состоит в указанном чате (chat_id неверный или бота удалили)."
        steps = [
            "Добавь бота в группу и сделай админом",
            "Отправь /chatid для автопочинки id",
            "Обнови CHAT_ID в .env",
        ]
    elif "not enough rights" in low or "rights" in low and "chat" in low:
        reason = "У бота нет прав в этом чате (отправка сообщений/комментариев запрещена)."
        steps = [
            "Сделай бота админом группы",
            "Проверь, что в ограничениях админа разрешено отправлять сообщения",
            "Проверь, что в самой группе не включён режим «только админы пишут»",
        ]
    elif "message can't be edited" in low:
        reason = "Комментарий уже существует, но бот не может его редактировать (чужой коммент)."
        steps = [
            "Отправь /sync — таблица будет опубликована новым комментарием",
        ]
    elif "flood" in low or "retry after" in low:
        reason = "Флуд-контроль Telegram: слишком частые публикации."
        steps = ["Подожди ~30–60 секунд и повтори команду."]
    elif "peer_id_invalid" in low or "peer id invalid" in low:
        reason = (
            "Некорректная пара (chat_id, message_id): скорее всего id поста канала "
            "передан в чат, который не является группой обсуждений этого канала "
            "(или наоборот)."
        )
        steps = [
            "chat_id должен быть ГРУППОЙ обсуждений (-100...)",
            "post_id — id поста в КАНАЛЕ",
            "Заново выполни /setpost реплаем на пост в группе",
        ]
    else:
        reason = "Неизвестная ошибка Telegram API при попытке оставить комментарий."
        steps = [
            "Скинь этот текст ошибки разработчику / посмотри полный лог: docker compose logs jam-bot",
            "Для проверки без комментариев используй /gen (обычное сообщение) и /sync",
        ]

    lines = [
        "🧾 <b>Ошибка комментария</b>",
        f"<b>Причина:</b> {reason}",
        "",
        f"<b>Контекст:</b> chat_id=<code>{chat_id}</code>, post_id=<code>{post_id}</code>",
        "<b>Raw:</b> <code>" + _escape(s[:400]) + "</code>",
        "",
        "<b>Что делать:</b>",
    ]
    for i, step in enumerate(steps, 1):
        lines.append(f"{i}. {step}")
    return "\n".join(lines)


def _escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
