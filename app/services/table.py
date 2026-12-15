"""Формирование текста таблицы слотов и inline-клавиатуры.

Время в тексте — как лежит в БД (naive МСК), без конвертаций.

Компактная клавиатура-сетка: колонки = таймслоты (по 4 в блоке),
ряды = инструменты. Заголовок блока — кнопки с временем (noop).

    [20:00][20:30][21:00][21:30]
    [🎸➕ ][🎸✅Ив][🎸➕ ][🎸➕  ]   гитара
    [🥁➕ ][🥁➕ ][🥁✅Ан][🥁➕ ]   барабаны
    [🎵➕ ][🎵➕ ][🎵➕ ][🎵✅Жж]   бас
    [🎹➕ ][🎹➕ ][🎹✅Лё][🎹➕ ]   клавиши/вокал/сакс

Кнопка ≤ ~16 символов, умещается даже на узких экранах.
"""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app.db.models import Jam, Slot
from app.services.jam_time import INSTRUMENTS, fmt_date, fmt_time

MAX_NAME_LEN = 5  # «✅Иван…» — имя в кнопке


def _inst_short(instrument: str) -> str:
    """Короткая метка инструмента (один эмодзи)."""
    if "Клавиши" in instrument or "Вокал" in instrument or "Саксофон" in instrument:
        return "🎹"
    if "Барабаны" in instrument:
        return "🥁"
    if "Бас" in instrument:
        return "🎵"
    return "🎸"


def _cell(s: Slot | None, user_id: int | None) -> tuple[str, str]:
    """(текст кнопки, callback_data) для одного слота."""
    if s is None:
        return ("▫️", "noop")
    icon = _inst_short(s.instrument)
    if s.user_id is None:
        return (f"{icon}➕", f"book:{s.id}")
    name = (s.user_name or "")[:MAX_NAME_LEN]
    if user_id is not None and s.user_id == user_id:
        return (f"{icon}❌{name}", f"cancel:{s.id}")
    return (f"{icon}✅{name}", f"taken:{s.id}")


def build_table_keyboard(jam: Jam, user_id: int | None = None) -> InlineKeyboardMarkup:
    """Сетка: ряд = инструмент, колонки = таймслоты, блоки по 4 колонки."""
    times: list[str] = []
    by_time: dict[str, dict[str, Slot]] = {}
    for s in sorted(jam.slots, key=lambda x: (x.starts_at, x.instrument)):
        t = fmt_time(s.starts_at)
        if t not in by_time:
            times.append(t)
            by_time[t] = {}
        by_time[t][s.instrument] = s

    builder = InlineKeyboardBuilder()
    for chunk_start in range(0, len(times), 4):
        chunk = times[chunk_start:chunk_start + 4]
        # заголовок блока — время сетов
        builder.row(*[
            InlineKeyboardButton(text=f"🕓 {t}", callback_data="noop") for t in chunk
        ])
        # один ряд на каждый инструмент
        for inst in INSTRUMENTS:
            row = []
            for t in chunk:
                text, cb = _cell(by_time[t].get(inst), user_id)
                row.append(InlineKeyboardButton(text=text, callback_data=cb))
            builder.row(*row)
        if chunk_start + 4 < len(times):
            builder.row(InlineKeyboardButton(text="▼ ещё сеты", callback_data="noop"))
    return builder.as_markup()


def build_table_text(jam: Jam) -> str:
    n_sets = len({fmt_time(s.starts_at) for s in jam.slots})
    booked = sum(1 for s in jam.slots if s.user_id is not None)
    return (
        f"🎶 <b>Джем {fmt_date(jam.starts_at)}, пятница</b>\n"
        f"⏰ {fmt_time(jam.starts_at)}–{fmt_time(jam.ends_at)} МСК · {n_sets} сетов × 30 мин\n"
        f"✋ Одна запись на человека · занято {booked}/{len(jam.slots)}\n\n"
        "<i>🎸 гитара · 🥁 барабаны · 🎵 бас · 🎹 клавиши/вокал/сакс\n"
        "➕ свободно · ✅ имя занято · ❌ отменить свой слот</i>"
    )


NOOP_MARKUP = InlineKeyboardMarkup(
    inline_keyboard=[[InlineKeyboardButton(text="🔄 Обновить таблицу", callback_data="noop")]]
)
