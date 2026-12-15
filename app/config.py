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
    # Список Telegram user id администраторов через запятую: "123,456"
    admin_ids: str = ""

    # --- Прокси (опционально) ---
    # Примеры:
    #   socks5://user:pass@host:1080
    #   socks5://host.docker.internal:10808   (прокси на хосте Windows, из контейнера Docker)
    # Пусто = без прокси.
    proxy_url: str = ""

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
