from sqlalchemy import ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from backend.models.base import Base


class OrderSheetTrack(Base):
    """Какой трек заказа лежал в Google-таблице после последней синхронизации.

    Трек правят в двух местах: в таблице и в админке. По одним только двум
    значениям не понять, где его поменяли. С этой отметкой видно: разошлась
    с ней таблица — правил владелец в таблице, разошёлся заказ — правили на сайте
    (см. services/sheets_tracks.py).

    Отдельная таблица, а не колонка в orders: заказы читают все воркеры, и до
    миграции новая колонка роняла бы их запросы при каждой такой выкладке.
    Нет строки — заказ с треком ещё ни разу не синхронизировали этим кодом.
    """

    __tablename__ = "order_sheet_tracks"

    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), primary_key=True)
    tracking_number: Mapped[str] = mapped_column(String(100), nullable=False)
