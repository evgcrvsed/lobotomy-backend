from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from backend.models.base import Base


class OrderTrackNotice(Base):
    """Письмо «появился трек-номер», которое ещё надо отправить покупателю.

    Строка появляется вместе с треком, перенесённым из Google-таблицы, — одной
    транзакцией, поэтому сбой почты или перезапуск воркера письмо не теряет.
    Отправили — строку удаляем (services/track_notices.py).
    """

    __tablename__ = "order_track_notices"

    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), primary_key=True)
    tracking_number: Mapped[str] = mapped_column(String(100), nullable=False)
    attempts: Mapped[int] = mapped_column(nullable=False, default=0, server_default="0")
    tried_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
