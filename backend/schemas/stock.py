from pydantic import BaseModel, Field

# Потолок — защита от опечатки (лишний ноль-другой), а не реальный предел склада.
# Столько же в AdminStockPage.jsx на фронтенде
MAX_STOCK_QUANTITY = 100_000


class StockSizeResponse(BaseModel):
    # Пустая строка — товар без размеров: остаток один на всё изделие
    size: str
    quantity: int
    # False — размера в карточке уже нет (переименовали или убрали), а вещи
    # на складе ещё числятся. Отдаём, чтобы остаток не пропал молча:
    # его можно перенести на новый размер и обнулить здесь
    in_catalog: bool


class StockProductResponse(BaseModel):
    product_id: int
    collection_id: int
    name: str
    # Цвета у нас — отдельные товары с одинаковым названием. На складе каждый
    # идёт своей карточкой, и цвет в подписи — то, что их различает
    color: str | None
    is_hidden: bool
    # Фото для списка; None — у товара нет ни одного
    image: str | None
    # Сначала размеры из карточки в её порядке, за ними — убранные, где ещё что-то лежит
    sizes: list[StockSizeResponse]


class StockUpdate(BaseModel):
    # Пустая строка — товар без размеров, поэтому min_length не ставим
    size: str = Field(..., max_length=20)
    # Количество целиком, а не «+1»: повтор запроса ничего не ломает,
    # и в базе всегда оказывается ровно то число, что видно на экране
    quantity: int = Field(..., ge=0, le=MAX_STOCK_QUANTITY)
    # Число, от которого считали правку. В базе уже другое — правку отклоняем (409):
    # иначе вкладка, открытая с утра, молча затёрла бы то, что днём поменяли
    # с телефона. None — записать без проверки
    expected: int | None = Field(default=None, ge=0, le=MAX_STOCK_QUANTITY)
