"""Формирование текста таблицы слотов и inline-клавиатуры.

Время в тексте — как лежит в БД (naive МСК), без конвертаций.

Клавиатура — сетка «одна строка = один таймслот»:

    заголовок:  [🕗 Время] [Гитара] [Бас] [Барабаны] [Другое]   ← шапка колонок (noop)
    ряд сета :  [20:00]    [  +   ] [ ✅Иван ] [  +  ] [  ×  ]
    ...

В ячейках НАЗВАНИЙ ИНСТРУМЕНТОВ НЕТ — только статус:
  «+»        — свободно, нажатие бронирует;
  «✅Ник»    — занят другим (нажатие не бронирует);
  «× Ник»    — ваша запись, нажатие отменяет.

Слоты, у которых сет уже начался/прошёл, в таблицу НЕ попадают.
"""

from __future__ import annotations

from datetime import datetime

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app.db.models import Jam, Slot
from app.services.jam_time import fmt_date, fmt_time, short_instrument
from app.utils.text import escape_html
from app.utils.now import now_msk

MAX_NAME_LEN = 6  # ник в кнопке: "✅" + 6 символов умещается в колонку


def _cell(s: Slot | None, user_id: int | None) -> tuple[str, str]:
    """(текст кнопки, callback_data) для одной ячейки — ОДНА СТРОКА, без названий.

    Название инструмента — в шапке таблицы (строкой выше), поэтому здесь
    только статус: «+», «✅Ник» или «× Ник» (своя запись — отмена).
    """
    if s is None:
        return ("—", "noop")
    if s.user_id is None:
        return ("+", f"book:{s.id}")
    who = (s.user_name or "?").replace("\n", " ").strip()[:MAX_NAME_LEN]
    if user_id is not None and s.user_id == user_id:
        return (f"× {who}", f"cancel:{s.id}")
    return (f"✅{who}", f"taken:{s.id}")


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


def _plain_name(s: Slot) -> str:
    who = (s.user_name or "неизвестный").replace("\n", " ").strip()
    return who or "неизвестный"


def taken_slot_alert_text(s: Slot, now: datetime | None = None) -> str:
    """Краткая инфа для alert-окна при клике на чужой занятый слот.

    Ссылки в alert некликабельны — саму ссылку бот показывает карточкой
    под таблицей (см. taken_slot_card_text).
    """
    who = _plain_name(s)
    uname = f" (@{s.user_username.lstrip('@')})" if s.user_username else ""
    lines = [
        f"🎸 Слот занят: {who}{uname}",
        f"🕗 {fmt_time(s.starts_at)}–{fmt_time(s.ends_at)} МСК · {s.instrument}",
    ]
    current = now if now is not None else now_msk()
    remaining = (s.starts_at - current).total_seconds()
    if remaining > 0:
        hours, minutes = int(remaining // 3600), int((remaining % 3600) // 60)
        parts = ([f"{hours} ч"] if hours else []) + [f"{minutes} мин"]
        lines.append(f"⏳ До начала: {' '.join(parts)}")
    if s.user_username:
        lines.append("👇 Ссылка на человека — под таблицей")
    return "\n".join(lines)


def taken_slot_card_text(s: Slot, is_mine: bool = False) -> str:
    """HTML карточки со ССЫЛКОЙ на занявшего (показывается вместо таблицы).

    is_mine=True — карточка открыта самим занявшим: добавляем подсказку,
    что слот можно отменить кнопкой ниже.
    """
    who = _plain_name(s)
    if is_mine:
        lines = [
            "🎸 <b>Это ваша запись</b>",
            f"🕗 {fmt_time(s.starts_at)}–{fmt_time(s.ends_at)} МСК · {s.instrument}",
            "",
            "Чтобы освободить слот — нажмите «🗑 Отменить мою запись».",
        ]
        return "\n".join(lines)
    lines = [
        "🎸 <b>Этот слот занят</b>",
        f"🕗 {fmt_time(s.starts_at)}–{fmt_time(s.ends_at)} МСК · {s.instrument}",
        "",
    ]
    if s.user_username:
        uname = s.user_username.lstrip("@")
        lines.append(f'👤 Занял: <a href="https://t.me/{uname}">@{escape_html(uname)}</a> ({escape_html(who)})')
        lines.append("Нажмите на имя или кнопку ниже, чтобы перейти в личку 💬")
    else:
        lines.append(f"👤 Занял: {escape_html(who)}")
        lines.append("Публичный @ник не задан — напишите человеку в чат.")
    return "\n".join(lines)


def build_table_keyboard(
    jam: Jam, user_id: int | None = None, now: datetime | None = None
) -> InlineKeyboardMarkup:
    """Шапка с названиями инструментов + по одному ряду на таймслот.

    ВАЖНО: таблица в группе — ОДНО сообщение для ВСЕХ, поэтому рисовать
    «× Ник» (крестик) у своей записи смысла нет — каждый бы видел крестик
    у последнего кликнувшего. Все занятые ячейки показываются одинаково
    для всех: «✅Ник» → клик открывает карточку занявшего, а ОТМЕНА своей
    записи — через кнопку «🗑 Отменить мою запись» внутри этой карточки.
    Параметр user_id оставлен для совместимости вызовов и больше не влияет
    на отрисовку.
    """
    viewer_id = None  # единый вид таблицы для всех участников чата
    builder = InlineKeyboardBuilder()
    cols = _columns(jam)

    # ── Шапка таблицы: названия инструментов как заголовки колонок ──
    header = [InlineKeyboardButton(text="🕗 Время", callback_data="noop")]
    header += [
        InlineKeyboardButton(text=short_instrument(c), callback_data="noop") for c in cols
    ]
    builder.row(*header)

    # ── Ряды: время + статус ячеек (+ / ✅ник / ×ник) ──
    for starts_at, by_inst in upcoming_sets(jam, now):
        row = [InlineKeyboardButton(text=fmt_time(starts_at), callback_data="noop")]
        for inst in cols:
            text, cb = _cell(by_inst.get(inst), viewer_id)
            row.append(InlineKeyboardButton(text=text, callback_data=cb))
        builder.row(*row)

    # Админская таблица (явный viewer_id=None, напр. публикация /open):
    # под сеткой — кнопки освобождения занятых слотов, чтобы админ мог
    # снять ЛЮБУЮ запись прямо из чата.
    if viewer_id is None:
        free_btns = [
            InlineKeyboardButton(
                text=f"🧹 {fmt_time(s.starts_at)} {short_instrument(s.instrument)}",
                callback_data=f"free:{s.id}",
            )
            for _, by_inst in upcoming_sets(jam, now)
            for s in by_inst.values()
            if s.user_id is not None
        ]
        for i in range(0, len(free_btns), 2):
            builder.row(*free_btns[i : i + 2])

    return builder.as_markup()


def build_table_text(jam: Jam, now: datetime | None = None) -> str:
    rows = upcoming_sets(jam, now)
    booked = sum(1 for s in jam.slots if s.user_id is not None)
    sets_line = " ".join(fmt_time(t) for t, _ in rows)
    return (
        f"🎶 <b>Джем {fmt_date(jam.starts_at)}, пятница</b>\n"
        f"⏰ {fmt_time(jam.starts_at)}–{fmt_time(jam.ends_at)} МСК · сеты по 30 мин\n"
        f"✋ Одна запись на человека · занято {booked}/{len(jam.slots)}\n"
        f"🕓 Сеты в таблице: {sets_line}\n\n"
        "<i>Строки — время сетов, столбцы — инструменты.\n"
        "+ свободно · ✅ник занят · ×ник ваш слот (нажмите, чтобы отменить)</i>"
    )


NOOP_MARKUP = InlineKeyboardMarkup(
    inline_keyboard=[[InlineKeyboardButton(text="🔄 Обновить таблицу", callback_data="noop")]]
)
