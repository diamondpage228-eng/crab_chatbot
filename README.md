# 🎶 Jam Bot — Telegram-бот записи на музыкальные джемы

Бот для чата Telegram-канала: публикация таблицы слотов по пятницам
(20:00–23:00 МСК, сеты по 30 минут), запись участников, напоминания в личку
за 2 часа до сета, админ-управление.

## Стек
Python 3.11+ · aiogram 3.x · SQLAlchemy 2.x (async, aiosqlite/asyncpg) · APScheduler · pydantic-settings · loguru · Docker

## Работа со временем (КРИТИЧНО)
- Все джемы — по **московскому времени**. В UI таймзон нет.
- В БД хранится **naive datetime, который уже является московским**; конвертаций при показе нет.
- Планировщик: `AsyncIOScheduler(timezone="Europe/Moscow")`.
- Единственный хелпер — `app/utils/now.py::now_msk()`.

## Структура
```
app/
├── main.py               # запуск: bot, dispatcher, scheduler
├── config.py             # pydantic-settings (.env)
├── db/
│   ├── models.py         # Jam / Slot / Reminder
│   ├── engine.py         # async engine + session_scope (sqlite|postgres)
│   └── repository.py     # SQL-операции, атомарное бронирование
├── services/
│   ├── jam_time.py       # инструменты, нарезка слотов, next_friday
│   ├── booking.py        # бизнес-правила записей
│   ├── table.py          # текст таблицы + inline-клавиатура
│   ├── table_service.py  # publish/edit_message_text одной карточкой
│   ├── jam_service.py    # генерация джема на пятницу + cron-задачи
│   └── reminders.py      # напоминания за 2 часа
├── handlers/
│   ├── user.py           # /start /help /my, callback book:/cancel:/taken:
│   └── admin.py          # /gen /refresh /release /slots, callback free:
└── utils/
    ├── now.py            # now_msk() — единственный источник «сейчас»
    └── logging.py        # loguru
```

## Бизнес-правила
- Один человек — **одна запись за джем** (проверка + понятный отказ).
- Двойное бронирование одного слота исключено атомарным
  `UPDATE slots ... WHERE id=? AND user_id IS NULL` (rowcount==1).
- Нельзя записаться/отменить начавшийся сет.
- Таблица висит **одним сообщением**: первая публикация — `send_message`,
  далее `edit_message_text`; если сообщение удалили в чате — перепубликация.
- Напоминание шлётся один раз на слот (таблица `reminders`), тик каждые 5 мин.

## Команды
Пользователи: `/start`, `/help`, `/my` — своя запись.
Админы (`ADMIN_IDS`): `/gen` — создать слоты на ближайшую пятницу и опубликовать таблицу;
`/refresh` — принудительно обновить таблицу; `/slots` — список занятых с id;
`/release <slot_id>` — освободить слот. Callback-кнопки: ➕ записаться, ❌ отменить,
🔒 занято, 🧹 (admin) освободить.

Автогенерация: cron **среда 12:00 МСК** (плюс вручную `/gen`).

## Запуск локально
```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # заполнить BOT_TOKEN, CHAT_ID, ADMIN_IDS
python -m app.main
```

## Docker (dev с bind mount)
```bash
docker compose up --build -d        # код, ./data и ./logs смонтированы в контейнер
docker compose logs -f bot
```
Прод: раскомментируйте сервис `db` (postgres) в `docker-compose.yml` и
поставьте `DATABASE_URL=postgresql+asyncpg://...` в `.env`.

## Тесты
```bash
pip install pytest
pytest tests/ -q
```
8 тестов: naive-МСК хелпер, нарезка слотов 20:00–23:00/30мин, «одна запись на человека»,
гонка за слот, отмена только своей, запрет прошедших слотов, рендер таблицы без
конвертаций tz, однократность напоминаний.
