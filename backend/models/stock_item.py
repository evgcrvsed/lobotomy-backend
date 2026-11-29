from sqlalchemy import CheckConstraint, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from backend.models.base import Base


class StockItem(Base):
    """Сколько вещей одного размера лежит на складе.

    Строка появляется при первом изменении количества: нет строки — значит, 0.
    Поэтому у нового товара (и у нового размера старого) остаток сразу нулевой,
    и при создании товара заводить здесь ничего не нужно.

    Размер хранится подписью, а не ссылкой на product_sizes: форма товара при
    каждом сохранении удаляет размеры и создаёт заново. Ссылка по id рвалась бы
    от любой правки описания, а колонка в самих product_sizes обнулялась бы.
    Подпись такую правку переживает.

    У товара без размеров (гобелен) остаток один на всё изделие — под пустой подписью.
    """

    __tablename__ = "stock_items"
    __table_args__ = (CheckConstraint("quantity >= 0", name="ck_stock_items_quantity_non_negative"),)

    # Удалили товар — его остатки уходят вместе с ним, на уровне самой базы:
    # связи в модели Product нет, ORM про эти строки не знает
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), primary_key=True)
    # 20, как у размера в позиции заказа (order_items.size)
    size: Mapped[str] = mapped_column(String(20), primary_key=True)
    quantity: Mapped[int] = mapped_column(nullable=False, default=0, server_default="0")
