"""Тесты бизнес-логики (без сети): записи, правила, таблица, напоминания.

Запуск: pytest -q
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from app.db.engine import dispose_engine, get_session_factory, init_db
from app.utils.now import now_msk


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    """Каждый тест — своя sqlite-файловая БД и детерминированные настройки."""
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/test.db")
    monkeypatch.setenv("BOT_TOKEN", "test")
    monkeypatch.setenv("CHAT_ID", "-100")
    monkeypatch.setenv("ADMIN_IDS", "1")
    from app.config import get_settings

    get_settings.cache_clear()
    yield
    asyncio.get_event_loop_policy()
    # dispose синхронно невозможна без loop; просто сбросим фабрики в чистом виде ниже
    monkeypatch.undo()
    get_settings.cache_clear()


def run(coro):
    """Запустить корутину ИЛИ async-функцию (фабрику) в чистом event loop."""
    import inspect

    async def wrapper():
        try:
            await init_db()
            if inspect.iscoroutine(coro):
                return await coro
            return await coro()
        finally:
            await dispose_engine()

    return asyncio.run(wrapper())


# ---------- utils/now ----------

def test_now_msk_is_naive():
    dt = now_msk()
    assert dt.tzinfo is None
    # московское время на 3 часа впереди UTC
    from datetime import timezone

    utc_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    delta = (dt - utc_naive).total_seconds()
    assert 2 * 3600 <= delta <= 4 * 3600


# ---------- jam_time ----------

def test_next_friday_always_friday():
    from app.services.jam_time import next_friday

    for h in range(0, 24, 5):
        base = datetime(2026, 12, 14, h, 0)  # понедельник
        nf = next_friday(base)
        assert nf.weekday() == 4


def test_slot_times_20_to_23_in_30min_slices():
    from app.services.jam_time import build_slot_times

    day = datetime(2026, 12, 18)  # пятница
    times = build_slot_times(day, 20, 23, 30)
    assert len(times) == 6
    assert times[0] == (datetime(2026, 12, 18, 20, 0), datetime(2026, 12, 18, 20, 30))
    assert times[-1] == (datetime(2026, 12, 18, 22, 30), datetime(2026, 12, 18, 23, 0))
    assert all(t.tzinfo is None for pair in times for t in pair)


# ---------- booking rules ----------

# «будущая пятница» относительно текущего момента — сеты всегда актуальны для таблицы
FUTURE = (now_msk() + timedelta(days=(4 - now_msk().weekday()) % 7 or 7)).replace(hour=20, minute=0, second=0, microsecond=0)


def _make_jam_with_slots(session, n=4):
    from app.db import repository as repo
    from app.services.jam_time import INSTRUMENTS

    async def inner():
        async with get_session_factory()() as s:
            times = [(FUTURE + timedelta(minutes=30 * i), FUTURE + timedelta(minutes=30 * (i + 1)))
                     for i in range(n)]
            jam = await repo.create_jam(s, FUTURE, times[-1][1], chat_id=-100)
            slots = await repo.create_slots(s, jam.id, times, INSTRUMENTS)
            await s.commit()
            return jam.id, [x.id for x in slots]

    return run(inner)


def test_book_success_and_one_per_user():
    from app.db import repository as repo
    from app.services.booking import book_slot

    jam_id, slot_ids = _make_jam_with_slots(None)

    async def inner():
        async with get_session_factory()() as s:
            jam = await repo.get_jam_by_id(s, jam_id)
            r1 = await book_slot(s, jam, slot_ids[0], user_id=42, user_name="Ivan")
            await s.commit()
            assert r1.ok and r1.changed

            # второй слот тем же юзером — отказ (один человек — одна запись)
            r2 = await book_slot(s, jam, slot_ids[2], user_id=42, user_name="Ivan")
            await s.commit()
            assert not r2.ok and "уже записаны" in r2.message

            # другой юзер на тот же слот — отказ (двойное бронирование)
            r3 = await book_slot(s, jam, slot_ids[0], user_id=77, user_name="Petr")
            await s.commit()
            assert not r3.ok and "заняли" in r3.message

            slot = await repo.get_slot(s, slot_ids[0])
            assert slot.user_id == 42

    run(inner)


def test_cancel_own_only_and_release():
    from app.db import repository as repo
    from app.services.booking import book_slot, cancel_slot

    jam_id, slot_ids = _make_jam_with_slots(None)

    async def inner():
        async with get_session_factory()() as s:
            jam = await repo.get_jam_by_id(s, jam_id)
            await book_slot(s, jam, slot_ids[0], 42, "Ivan")
            await s.commit()

            bad = await cancel_slot(s, jam, slot_ids[0], user_id=999)
            assert not bad.ok

            ok = await cancel_slot(s, jam, slot_ids[0], user_id=42)
            await s.commit()
            assert ok.ok and ok.changed
            slot = await repo.get_slot(s, slot_ids[0])
            assert slot.user_id is None and slot.is_free

    run(inner)


def test_cannot_book_past_slot():
    from app.db import repository as repo
    from app.services.booking import book_slot

    async def make():
        async with get_session_factory()() as s:
            past = datetime(2026, 12, 11, 20, 0)
            jam = await repo.create_jam(s, past, past + timedelta(hours=3), -100)
            slots = await repo.create_slots(s, jam.id, [(past, past + timedelta(minutes=30))], ["🎸 Гитара"])
            await s.commit()
            return jam.id, slots[0].id

    jam_id, slot_id = run(make)

    async def inner():
        async with get_session_factory()() as s:
            jam = await repo.get_jam_by_id(s, jam_id)
            r = await book_slot(s, jam, slot_id, 42, "Ivan")
            assert not r.ok and "начался" in r.message

    run(inner)


# ---------- table rendering ----------

def test_table_text_contains_slots_and_no_tz_conversion():
    from datetime import timedelta

    from app.db import repository as repo
    from app.services.table import build_table_keyboard, build_table_text
    from app.utils.now import now_msk

    jam_id, slot_ids = _make_jam_with_slots(None)

    async def inner():
        async with get_session_factory()() as s:
            jam = await repo.get_jam_by_id(s, jam_id)
            # фиксируем «сейчас» так, чтобы все сеты джема были в будущем
            fake_now = min(x.starts_at for x in jam.slots) - timedelta(hours=1)
            text = build_table_text(jam, now=fake_now)
            assert "20:00" in text and "21:30" in text  # ровно как в БД, без конвертаций
            kb = build_table_keyboard(jam, user_id=None, now=fake_now)
            rows = kb.inline_keyboard
            datas = [b.callback_data for row in rows for b in row]
            texts = [b.text for row in rows for b in row]
            assert any(d.startswith("book:") for d in datas)
            # один ряд = один таймслот: первая кнопка ряда — время сета (две строки)
            assert rows[0][0].text.startswith("🕗 20:00")
            assert rows[1][0].text.startswith("🕗 20:30")
            assert len(rows) == 4  # 4 сета по 30 минут
            # в ряду: время + 4 колонки-инструмента словами
            assert len(rows[0]) == 5
            cell_texts = [b.text for b in rows[0][1:]]
            assert any(t.split("\n")[0] == "Гитара" for t in cell_texts)
            assert any(t.split("\n")[0] == "Барабаны" for t in cell_texts)
            assert any(t.split("\n")[0] == "Бас" for t in cell_texts)
            assert any(t.split("\n")[0] == "Другое" for t in cell_texts)
            # нижняя строка свободной ячейки — статус
            assert all("➕" in t or "▫️" in t for t in cell_texts)

    run(inner)


def test_past_sets_hidden_from_table():
    """Сеты, которые уже начались, не должны быть в таблице."""
    from datetime import timedelta

    from app.db import repository as repo
    from app.services.table import build_table_keyboard
    from app.utils.now import now_msk

    # слоты относительно реального «сейчас»: один прошёл, один в будущем
    async def make():
        from app.db.engine import session_scope

        async for s in session_scope():
            n = now_msk()
            jam = await repo.create_jam(s, n + timedelta(hours=2), n + timedelta(hours=5), -100)
            past = await repo.create_slots(
                s, jam.id, [(n - timedelta(minutes=30), n)], ["Гитара"]
            )
            fut = await repo.create_slots(
                s, jam.id, [(n + timedelta(hours=3), n + timedelta(hours=4))], ["Гитара"]
            )
            await s.commit()
            return jam.id, past[0].id, fut[0].id

    jam_id, past_id, fut_id = run(make)

    async def inner():
        async with get_session_factory()() as s:
            jam = await repo.get_jam_by_id(s, jam_id)
            kb = build_table_keyboard(jam)
            datas = [b.callback_data for row in kb.inline_keyboard for b in row]
            assert f"book:{fut_id}" in datas
            assert f"book:{past_id}" not in datas
            assert len(kb.inline_keyboard) == 1  # только будущий сет

    run(inner)


# ---------- reminders ----------

class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))


def test_reminders_sent_once_within_window():
    from app.db import repository as repo
    from app.services.reminders import check_and_send_reminders

    async def make():
        async with get_session_factory()() as s:
            now = now_msk()
            # сет через 1 час — попадает в окно 2 часов
            start = (now + timedelta(hours=1)).replace(second=0, microsecond=0)
            jam = await repo.create_jam(s, start, start + timedelta(hours=3), -100)
            slots = await repo.create_slots(s, jam.id, [(start, start + timedelta(minutes=30))], ["🥁 Барабаны"])
            await repo.try_book_slot(s, jam_id=jam.id, slot_id=slots[0].id, user_id=42, user_name="Ivan", booked_at=now)
            await s.commit()

    run(make)

    async def inner():
        bot = FakeBot()
        async with get_session_factory()() as s:
            n1 = await check_and_send_reminders(s, bot)
        assert n1 == 1
        assert bot.sent[0][0] == 42
        assert "через 2 часа" in bot.sent[0][1]
        # повторный тик — не шлём снова
        async with get_session_factory()() as s:
            n2 = await check_and_send_reminders(s, bot)
        assert n2 == 0

    run(inner)
