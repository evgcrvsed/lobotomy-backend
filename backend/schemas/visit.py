from datetime import date

from pydantic import BaseModel


class SourceCount(BaseModel):
    """Сколько заходов пришло с одной площадки. source — ключ из SOURCE_RULES."""

    source: str
    visits: int


class OtherHost(BaseModel):
    """Незнакомая площадка из «Другого» — чтобы её было видно поимённо."""

    host: str
    visits: int


class TrafficStats(BaseModel):
    date_from: date
    date_to: date
    total: int
    sources: list[SourceCount]  # по убыванию числа заходов
    other_hosts: list[OtherHost]


class ProductViews(BaseModel):
    """Сколько раз открывали карточку одного товара за период."""

    product_id: int
    name: str
    # Цвета у нас — отдельные товары с одинаковым названием: без цвета
    # две строки списка было бы не различить
    color: str | None
    views: int


class ProductViewsStats(BaseModel):
    date_from: date
    date_to: date
    # по убыванию числа открытий; товары, которые не открывали, — в конце с нулём
    products: list[ProductViews]
