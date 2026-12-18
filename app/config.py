"""Конфигурация приложения (pydantic-settings).

Все настройки читаются из переменных окружения / .env файла.
"""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Telegram ---
    bot_token: str = ""
    # ID чата канала, куда публикуется таблица слотов (может быть -100...)
    chat_id: int = 0
    # ID поста в канале, под которым публикуется таблица-комментарий.
    # Ставится автоматически командой /setpost (ответьте ею на пост канала)
    # или задаётся вручную в .env. 0 = не задан.
    discussion_post_id: int = 0
    # Список Telegram user id администраторов через запятую: "123,456"
    admin_ids: str = ""

    # --- Прокси (опционально) ---
    # Формат — обычный URL прокси, поддерживаемый aiohttp-socks / aiohttp:
    #   socks5://user:pass@host:1080          (приватный SOCKS5)
    #   socks5://host.docker.internal:10808   (локальный прокси-клиент на хосте Windows)
    #   http://user:pass@host:3128            (HTTP/CONNECT-прокси, в т.ч. платные резидентные)
    # Пусто = без прокси.
    proxy_url: str = ""

    # --- Резервные IP для api.telegram.org (обход DNS-блокировок) ---
    # Если Telegram блокируется подменой DNS, можно ходить напрямую по IP.
    # true = разрешить переключение на IP-режим при сетевой ошибке.
    telegram_ip_fallback: bool = True
    # Список IP api.telegram.org через запятую (по умолчанию — известные публичные).
    telegram_ips: str = "149.154.167.220,149.154.166.110,91.108.56.130"

    @property
    def telegram_ip_list(self) -> list[str]:
        return [x.strip() for x in self.telegram_ips.split(",") if x.strip()]

    # --- Отладка ---
    # true: при нажатии на слот ВСЕГДА перерисовывать таблицу (edit_message_text),
    # даже если сервис посчитал, что состояние не изменилось. Лечит случай, когда
    # бронь в БД есть, а карточка в чате «не обновилась».
    force_table_refresh_on_book: bool = True

    # --- База данных ---
    # Локально: sqlite+aiosqlite:///./data/jam.db
    # Прод:     postgresql+asyncpg://user:pass@host:5432/jams
    database_url: str = "sqlite+aiosqlite:///./data/jam.db"

    # --- Джемы ---
    # День недели (0=Пн ... 4=Пт) и время начала/конца в МОСКОВСКОМ времени
    jam_weekday: int = 4                 # пятница
    jam_start_hour: int = 20             # 20:00 МСК
    jam_end_hour: int = 23               # 23:00 МСК
    slot_minutes: int = 30               # длительность сета
    reminder_before_hours: int = 2       # напоминание за 2 часа до сета

    @property
    def admin_id_set(self) -> set[int]:
        return {int(x.strip()) for x in self.admin_ids.split(",") if x.strip()}

    def is_admin(self, user_id: int | None) -> bool:
        return user_id is not None and user_id in self.admin_id_set


@lru_cache
def get_settings() -> Settings:
    return Settings()
