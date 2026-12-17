"""Одноразовые pending-брони (защита от автозахвата и устаревших кнопок).

Механизм:
1. Клик по «+» в таблице НЕ бронирует слот. Бот создаёт временную заявку
   (токен) и шлёт её автору клика ЛИЧНЫМ сообщением с кнопкой «✅ Подтвердить».
2. Запись в БД происходит только при нажатии кнопки подтверждения, причём
   заявка проверяется атомарно: consume() забирает её ровно один раз.
3. Если за это время слот заняли / джем сменился / сет начался / заявка
   протухла — пользователь получает понятный alert, слот НЕ трогается.

Заявки живут только в памяти процесса (TTL 5 минут): перезапуск бота их
сбрасывает — это безопасно, запись просто надо оформить заново. Токены
случайные, поэтому чужая/подставная callback-кнопка не сработает.
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass

_TTL_SECONDS = 300


@dataclass
class PendingBooking:
    token: str
    slot_id: int
    jam_id: int
    user_id: int
    user_name: str
    user_username: str | None
    created_at: float


_pending: dict[str, PendingBooking] = {}


def create(
    *,
    slot_id: int,
    jam_id: int,
    user_id: int,
    user_name: str,
    user_username: str | None,
) -> PendingBooking:
    """Новая заявка; у этого пользователя аннулируются его старые заявки."""
    _gc()
    # Одна активная заявка на человека — иначе после пары кликов можно
    # подтвердить обе и получить два слота (нарушение правила «1 запись»).
    for tok in [t for t, p in _pending.items() if p.user_id == user_id]:
        _pending.pop(tok, None)
    pb = PendingBooking(
        token=secrets.token_urlsafe(8),
        slot_id=slot_id,
        jam_id=jam_id,
        user_id=user_id,
        user_name=user_name,
        user_username=user_username,
        created_at=time.monotonic(),
    )
    _pending[pb.token] = pb
    return pb


def peek(token: str) -> PendingBooking | None:
    pb = _pending.get(token)
    if pb is None:
        return None
    if time.monotonic() - pb.created_at > _TTL_SECONDS:
        _pending.pop(token, None)
        return None
    return pb


def consume(token: str) -> PendingBooking | None:
    """Атомарно забрать заявку (одноразовая). None — нет/протухла/уже нажата."""
    pb = _pending.pop(token, None)
    if pb is None:
        return None
    if time.monotonic() - pb.created_at > _TTL_SECONDS:
        return None
    return pb


def _gc() -> None:
    now = time.monotonic()
    for tok in [t for t, p in _pending.items() if now - p.created_at > _TTL_SECONDS]:
        _pending.pop(tok, None)
