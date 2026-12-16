"""Модели SQLAlchemy (async, 2.x).

КРИТИЧНО по времени: все DateTime-колонки хранят NAIVE datetime,
которое УЖЕ является московским временем. Никаких tzinfo в БД.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Jam(Base):
    """Один джем: публикация таблицы слотов в чат.

    starts_at/ends_at — naive МСК.
    message_id — id сообщения с таблицей в чате (для edit_message_text).
    """

    __tablename__ = "jams"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    starts_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    ends_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    is_active: Mapped[bool] = mapped_column(default=True, nullable=False)

    slots: Mapped[list["Slot"]] = relationship(
        back_populates="jam",
        cascade="all, delete-orphan",
        order_by="Slot.starts_at",
        lazy="selectin",
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Jam id={self.id} starts_at={self.starts_at} active={self.is_active}>"


class Slot(Base):
    """Сет на джеме (например, 20:00–20:30)."""

    __tablename__ = "slots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    jam_id: Mapped[int] = mapped_column(ForeignKey("jams.id", ondelete="CASCADE"), index=True)
    instrument: Mapped[str] = mapped_column(String(64), nullable=False)
    starts_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    ends_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    user_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    # Telegram-username (@ник) — нужен, чтобы в окне по чужому слоту
    # показать прямую ссылку на человека (t.me/<username>).
    user_username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    booked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    jam: Mapped["Jam"] = relationship(back_populates="slots")

    __table_args__ = (
        # Жёсткое правило «один человек — одна запись за джем» на уровне БД:
        # NULL (свободные слоты) в уникальном индексе не участвуют.
        UniqueConstraint("jam_id", "user_id", name="uq_slots_jam_user"),
    )

    @property
    def is_free(self) -> bool:
        return self.user_id is None

    def __repr__(self) -> str:  # pragma: no cover
        who = self.user_name if self.user_id else "—"
        return f"<Slot {self.instrument} {self.starts_at:%H:%M} -> {who}>"


class Reminder(Base):
    """Отмечает, что напоминание по слоту уже отправлено (защита от повторов)."""

    __tablename__ = "reminders"
    __table_args__ = (UniqueConstraint("slot_id", name="uq_reminder_slot"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    slot_id: Mapped[int] = mapped_column(ForeignKey("slots.id", ondelete="CASCADE"), unique=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
