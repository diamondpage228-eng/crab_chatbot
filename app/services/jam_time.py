"""Доменные константы и планирование слотов джема.

Время — МОСКОВСКОЕ, naive (см. app/utils/now.py).
"""

from __future__ import annotations

from datetime import datetime, timedelta

# Инструменты джема: гитара, барабаны, бас, клавиши/вокал/саксофон
INSTRUMENTS: list[str] = [
    "🎸 Гитара",
    "🥁 Барабаны",
    "🎸 Бас",
    "🎹 Клавиши / 🎤 Вокал / 🎷 Саксофон",
]


def next_friday(now: datetime, weekday: int = 4) -> datetime:
    """Дата ближайшей пятницы (04:00 утра МСК того дня — дата, без времени джема).

    Если сегодня пятница и джем ещё не начался — возвращаем сегодня.
    Вход `now` — naive МСК.
    """
    days_ahead = (weekday - now.weekday()) % 7
    # Если сегодня пятница, но время уже позднее полудня — считаем, что на сегодня уже поздно
    if days_ahead == 0 and now.hour >= 18:
        days_ahead = 7
    return (now + timedelta(days=days_ahead)).replace(hour=0, minute=0, second=0, microsecond=0)


def build_slot_times(
    day: datetime,
    start_hour: int,
    end_hour: int,
    slot_minutes: int,
) -> list[tuple[datetime, datetime]]:
    """Нарезает интервал джема на сеты. Возвращает [(starts_at, ends_at), ...] (naive МСК)."""
    jam_start = day.replace(hour=start_hour, minute=0, second=0, microsecond=0)
    jam_end = day.replace(hour=end_hour, minute=0, second=0, microsecond=0)
    slots: list[tuple[datetime, datetime]] = []
    cur = jam_start
    step = timedelta(minutes=slot_minutes)
    while cur + step <= jam_end:
        slots.append((cur, cur + step))
        cur += step
    return slots


_SHORT_NAMES: dict[str, str] = {
    "🎸 Гитара": "Гитара",
    "🥁 Барабаны": "Барабаны",
    "🎸 Бас": "Бас",
    "🎹 Клавиши / 🎤 Вокал / 🎷 Саксофон": "Другое",
}


def short_instrument(instrument: str) -> str:
    """Короткое слово для кнопки (без эмодзи): Гитара/Барабаны/Бас/Другое."""
    return _SHORT_NAMES.get(instrument, instrument)


def fmt_time(dt: datetime) -> str:
    """HH:MM — без всяких конвертаций, dt уже московское."""
    return dt.strftime("%H:%M")


def fmt_date(dt: datetime) -> str:
    return dt.strftime("%d.%m.%Y")
