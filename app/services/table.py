"""Формирование текста таблицы слотов и inline-клавиатуры.

Время в тексте — как лежит в БД (naive МСК), без конвертаций.
"""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app.db.models import Jam, Slot
from app.services.jam_time import fmt_date, fmt_time


def _slot_line(slot: Slot) -> str:
    if slot.user_id is not None:
        status = f"✅ {slot.user_name}"
    else:
        status = "🕓 свободно"
    return f"{fmt_time(slot.starts_at)}–{fmt_time(slot.ends_at)} · {slot.instrument} · {status}"


def build_table_text(jam: Jam) -> str:
    header = (
        f"🎶 <b>Джем {fmt_date(jam.starts_at)} (пятница)</b>\n"
        f"⏰ {fmt_time(jam.starts_at)}–{fmt_time(jam.ends_at)} МСК · сеты по 30 минут\n"
        f"✋ Один человек — одна запись за джем. Кнопка под своим сетом.\n"
    )

    groups: dict[str, list[Slot]] = {}
    for s in jam.slots:
        groups.setdefault(s.instrument, []).append(s)

    lines = [header]
    for instrument, slots in groups.items():
        lines.append(f"\n<b>{instrument}</b>")
        for s in sorted(slots, key=lambda x: x.starts_at):
            lines.append(_slot_line(s))
    return "\n".join(lines)


def build_table_keyboard(jam: Jam, user_id: int | None = None) -> InlineKeyboardMarkup:
    """Кнопки на все слоты: свободные — «Записаться», свои — «Отменить», чужие — заняты.

    Нажатие на занятый чужой слот бот корректно отклоняет в обработчике.
    """
    builder = InlineKeyboardBuilder()
    for s in sorted(jam.slots, key=lambda x: (x.starts_at, x.instrument)):
        label_time = fmt_time(s.starts_at)
        short_inst = s.instrument.split("/")[-1].strip().split(" ")[-1]
        if s.user_id is None:
            builder.button(text=f"➕ {label_time} {short_inst}", callback_data=f"book:{s.id}")
        elif user_id is not None and s.user_id == user_id:
            builder.button(text=f"❌ {label_time} {short_inst}", callback_data=f"cancel:{s.id}")
        else:
            builder.button(text=f"🔒 {label_time} {short_inst}", callback_data=f"taken:{s.id}")
    builder.adjust(2)
    return builder.as_markup()


NOOP_MARKUP = InlineKeyboardMarkup(
    inline_keyboard=[[InlineKeyboardButton(text="🔄 Обновить таблицу", callback_data="noop")]]
)
