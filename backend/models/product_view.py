from datetime import date

from sqlalchemy import Date, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column

from backend.models.base import Base


class ProductView(Base):
    """Сколько раз за день открывали карточку товара — одна строка на товар и день.

    Это не журнал открытий, а готовое число: кто и откуда пришёл, здесь не хранится
    (за этим — visits). Поэтому таблица растёт на строку в день на товар, а не
    на строку с каждого посетителя.

    По дням, а не одним числом на товар — чтобы в админке работал тот же выбор
    периода, что и у остальных отчётов. Итог из дней сложить можно, а разложить
    готовый итог обратно по дням — уже нет.

    Строка появляется с первым открытием за день: нет строки — открытий не было.
    """

    __tablename__ = "product_views"

    # Удалили товар — его просмотры уходят вместе с ним, на уровне самой базы
    # (как остатки в stock_items): связи в модели Product нет, ORM про эти строки не знает
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), primary_key=True)
    # День по часовому поясу отчётов (REPORT_TZ), а не по UTC — иначе ночное
    # открытие уезжало бы во вчерашний день, как и ночная покупка в отчёте о доходе
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    views: Mapped[int] = mapped_column(nullable=False, default=0, server_default="0")
