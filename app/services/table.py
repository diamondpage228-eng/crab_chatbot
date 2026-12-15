"""Формирование текста таблицы слотов и inline-клавиатуры.

Время в тексте — как лежит в БД (naive МСК), без конвертаций.

Структура клавиатуры — ОДИН РЯД НА ТАЙМСЛОТ, колонки = инструменты:

    [🕗 20:00] [🎸➕      ] [🥁➕      ] [🎵✅Иван] [🎹➕      ]
    [🕗 20:30] [🎸➕      ] [🥁✅Анна] [🎵➕      ] [🎹➕      ]
    ...

Легенда кнопок: ➕ свободно · ✅ имя занято · ❌ ваш слот (отмена).
Кнопка ≤ ~16 символов — умещается даже на узких экранах.

Слоты, у которых сет уже начался/прошёл, в таблицу НЕ попадают:
записаться/отменить их нельзя, показывать бессмысленно.
"""

from __future__ import annotations

from datetime import datetime

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app.db.models import Jam, Slot
from app.services.jam_time import INSTRUMENTS, fmt_date, fmt_time
from app.utils.now import now_msk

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
    """(текст кнопки, callback_data) для одной ячейки сетa."""
    if s is None:
        return ("▫️", "noop")
    icon = _inst_short(s.instrument)
    if s.user_id is None:
        return (f"{icon}➕", f"book:{s.id}")
    name = (s.user_name or "")[:MAX_NAME_LEN]
    if user_id is not None and s.user_id == user_id:
        return (f"{icon}❌{name}", f"cancel:{s.id}")
    return (f"{icon}✅{name}", f"taken:{s.id}")


def upcoming_sets(jam: Jam, now: datetime | None = None) -> list[tuple[datetime, dict[str, Slot]]]:
    """Слоты ещё не начавшихся сетов, сгруппированные по времени старта.

    Возвращает список строк: [(starts_at, {instrument: Slot}), ...].
    """
    current = now if now is not None else now_msk()
    groups: dict[datetime, dict[str, Slot]] = {}
    for s in jam.slots:
        if s.starts_at <= current:
            continue  # сет идёт/прошёл — не показываем
        groups.setdefault(s.starts_at, {})[s.instrument] = s
    return sorted(groups.items(), key=lambda kv: kv[0])


def build_table_keyboard(
    jam: Jam, user_id: int | None = None, now: datetime | None = None
) -> InlineKeyboardMarkup:
    """Один ряд = один таймслот; колонки: время, гитара, барабаны, бас, другое."""
    builder = InlineKeyboardBuilder()
    for starts_at, by_inst in upcoming_sets(jam, now):
        row = [InlineKeyboardButton(text=f"🕗 {fmt_time(starts_at)}", callback_data="noop")]
        for inst in INSTRUMENTS:
            text, cb = _cell(by_inst.get(inst), user_id)
            row.append(InlineKeyboardButton(text=text, callback_data=cb))
        builder.row(*row)
    return builder.as_markup()


def build_table_text(jam: Jam, now: datetime | None = None) -> str:
    rows = upcoming_sets(jam, now)
    total_sets = len({s.starts_at for s in jam.slots})
    booked = sum(1 for s in jam.slots if s.user_id is not None)
    left = len(rows)
    return (
        f"🎶 <b>Джем {fmt_date(jam.starts_at)}, пятница</b>\n"
        f"⏰ {fmt_time(jam.starts_at)}–{fmt_time(jam.ends_at)} МСК · сеты по 30 мин\n"
        f"✋ Одна запись на человека · занято {booked}/{len(jam.slots)}\n"
        f"🕓 Осталось сетов в таблице: {left}\n\n"
        "<i>🎸 гитара · 🥁 барабаны · 🎵 бас · 🎹 клавиши/вокал/сакс\n"
        "➕ свободно · ✅ имя занято · ❌ отменить свой слот</i>"
    )


NOOP_MARKUP = InlineKeyboardMarkup(
    inline_keyboard=[[InlineKeyboardButton(text="🔄 Обновить таблицу", callback_data="noop")]]
)
