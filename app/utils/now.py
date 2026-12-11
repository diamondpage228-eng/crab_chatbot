"""Единственный хелпер работы со временем.

КРИТИЧНО: всё время в проекте — МОСКОВСКОЕ.
В БД хранится naive datetime (без tzinfo), которое УЖЕ является московским.
Никаких конвертаций при показе пользователю.
"""

from datetime import datetime
from zoneinfo import ZoneInfo

MSK = ZoneInfo("Europe/Moscow")


def now_msk() -> datetime:
    """Текущее московское время как naive datetime."""
    return datetime.now(MSK).replace(tzinfo=None)
