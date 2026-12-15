"""Формирование текста таблицы слотов и inline-клавиатуры.

Время в тексте — как лежит в БД (naive МСК), без конвертаций.

Структура клавиатуры — ОДИН РЯД НА ТАЙМСЛОТ, колонки = инструменты:

    [20:00]  [Гитара     ] [Барабаны   ] [Бас        ] [Другое     ]
             [–20:30     ] [➕ свободно ] [✅ Иван    ] [➕ свободно ] [✅ Пётр      ]

Каждая кнопка-ячейка — ДВЕ СТРОКИ: сверху слово (инструмент), снизу статус:
«➕ свободно», «✅ <ник>» (занято кем-то), «❌ <вы>» (ваш слот — отмена нажатием).

Слоты, у которых сет уже начался/прошёл, в таблицу НЕ попадают:
записаться/отменить их нельзя, показывать бессмысленно.
"""

from __future__ import annotations

from datetime import datetime

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app.db.models import Jam, Slot
from app.services.jam_time import fmt_date, fmt_time, short_instrument
from app.utils.now import now_msk

MAX_NAME_LEN = 12  # ник в кнопке умещается без обрезки до 3 символов


def _cell(s: Slot | None, user_id: int | None) -> tuple[str, str]:
    """(текст кнопки, callback_data) для одной ячейки.

    Текст — ДВЕ СТРОКИ: сверху слово-инструмент, снизу статус:
    «+» (свободно) или ник (занято). Никаких эмодзи-иконок в кнопках —
    только слова, чтобы текст читался крупно и не мельчил.
    """
    if s is None:
        return ("—\n·", "noop")
    name = short_instrument(s.instrument) or "Слот"
    if s.user_id is None:
        return (f"{name}\n+", f"book:{s.id}")
    who = (s.user_name or "??").replace("\n", " ")[:MAX_NAME_LEN]
    if user_id is not None and s.user_id == user_id:
        # своя запись: нижняя строка с подсказкой «отмена»
        return (f"{name}\n{who} ×", f"cancel:{s.id}")
    return (f"{name}\n{who}", f"taken:{s.id}")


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


def _columns(jam: Jam) -> list[str]:
    """Порядок колонок-инструментов: по первому появлению в слотах джема."""
    cols: list[str] = []
    for s in sorted(jam.slots, key=lambda x: (x.starts_at, x.id)):
        if s.instrument not in cols:
            cols.append(s.instrument)
    return cols


def build_table_keyboard(
    jam: Jam, user_id: int | None = None, now: datetime | None = None
) -> InlineKeyboardMarkup:
    """Один ряд = один таймслот; колонки: время, гитара, барабаны, бас, другое."""
    builder = InlineKeyboardBuilder()
    for starts_at, by_inst in upcoming_sets(jam, now):
        # Кнопка времени — ОДНА строка "20:00", чтобы не мельчила.
        time_btn = InlineKeyboardButton(
            text=fmt_time(starts_at), callback_data="noop"
        )
        row = [time_btn]
        for inst in _columns(jam):
            text, cb = _cell(by_inst.get(inst), user_id)
            row.append(InlineKeyboardButton(text=text, callback_data=cb))

        # Админ видит свою запись в ЧАТЕ (user_id=None): добавляем в ряд
        # кнопку 🧹 на каждый занятый слот — иначе админ физически не может
        # отменить/освободить слот и «слоты не занимаются» с его точки зрения.
        if user_id is None:
            for s in by_inst.values():
                if s.user_id is not None:
                    row.append(
                        InlineKeyboardButton(
                            text=f"🧹 {short_instrument(s.instrument)}",
                            callback_data=f"free:{s.id}",
                        )
                    )
        builder.row(*row)
    return builder.as_markup()


def _slot_end(by_inst: dict[str, Slot], starts_at: datetime) -> datetime:
    """Конец сета берём из любого слота ряда (все одинаковые по длительности)."""
    any_slot = next(iter(by_inst.values()), None)
    return any_slot.ends_at if any_slot is not None else starts_at


def build_table_text(jam: Jam, now: datetime | None = None) -> str:
    rows = upcoming_sets(jam, now)
    booked = sum(1 for s in jam.slots if s.user_id is not None)
    sets_line = " ".join(fmt_time(t) for t, _ in rows)
    return (
        f"🎶 <b>Джем {fmt_date(jam.starts_at)}, пятница</b>\n"
        f"⏰ {fmt_time(jam.starts_at)}–{fmt_time(jam.ends_at)} МСК · сеты по 30 мин\n"
        f"✋ Одна запись на человека · занято {booked}/{len(jam.slots)}\n"
        f"🕓 Сеты в таблице: {sets_line}\n\n"
        "<i>Строки — время, столбцы — инструменты.\n"
        "➕ свободно · ✅ занят · ❌ ваш слот (нажмите, чтобы отменить)</i>"
    )


NOOP_MARKUP = InlineKeyboardMarkup(
    inline_keyboard=[[InlineKeyboardButton(text="🔄 Обновить таблицу", callback_data="noop")]]
)
