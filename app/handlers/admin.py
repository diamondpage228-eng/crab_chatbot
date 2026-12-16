"""Админ-хендлеры: генерация слотов, освобождение, принудительное обновление."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message

from app.config import get_settings
from app.db import repository as repo
from app.services.booking import admin_release_slot
from app.services.jam_service import describe_next_friday, generate_friday_jam
from app.services.repair import dedupe_user_bookings
from app.services.table import build_table_keyboard, build_table_text
from app.services.table_service import publish_or_update_table

router = Router(name="admin")


def _is_admin(event) -> bool:
    settings = get_settings()
    user = event.from_user
    return user is not None and settings.is_admin(user.id)


@router.message(Command("gen"))
async def cmd_gen(message: Message) -> None:
    """Сгенерировать слоты на ближайшую пятницу и опубликовать таблицу."""
    if not _is_admin(message):
        await message.answer("⛔ Доступ только для админов.")
        return
    from app.db.engine import session_scope

    async for session in session_scope():
        jam = await generate_friday_jam(session, message.bot)
        if jam is None:
            await message.answer("❌ Не удалось создать джем (см. логи).")
            return
        await message.answer(
            f"✅ Джем #{jam.id} создан: {describe_next_friday()}\nТаблица опубликована в чат."
        )
        break


@router.message(Command("refresh"))
async def cmd_refresh(message: Message) -> None:
    """Принудительно обновить таблицу активного джема."""
    if not _is_admin(message):
        await message.answer("⛔ Доступ только для админов.")
        return
    from app.db.engine import session_scope

    async for session in session_scope():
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
        break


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

    async for session in session_scope():
        result = await admin_release_slot(session, slot_id)
        await message.answer(result.message)
        if result.changed:
            jam = await repo.get_active_jam(session)
            if jam is not None:
                fresh = await repo.get_jam_with_fresh_slots(session, jam.id)
                if fresh is not None:
                    await publish_or_update_table(session, message.bot, fresh)
        break


@router.message(Command("slots"))
async def cmd_slots(message: Message) -> None:
    """Показать занятые слоты с id (для /release)."""
    if not _is_admin(message):
        await message.answer("⛔ Доступ только для админов.")
        return
    from app.db.engine import session_scope

    async for session in session_scope():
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
        break


@router.callback_query(F.data.startswith("free:"))
async def cb_free(cb: CallbackQuery) -> None:
    """Кнопка 🧹 у занятого слота в админ-режиме."""
    if not _is_admin(cb):
        await cb.answer("Только для админов", show_alert=True)
        return
    slot_id = int(cb.data.split(":", 1)[1])
    from app.db.engine import session_scope

    async for session in session_scope():
        result = await admin_release_slot(session, slot_id)
        jam = await repo.get_active_jam(session)
        if jam is not None:
            fresh = await repo.get_jam_with_fresh_slots(session, jam.id)
            await publish_or_update_table(session, cb.bot, fresh or jam)
        await cb.answer(result.message, show_alert=True)
        break
