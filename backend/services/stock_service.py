from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.models import Product, StockItem

# Под этой подписью лежит остаток товара без размеров
NO_SIZE = ""


class StockProductNotFoundError(Exception):
    pass


class StockSizeNotFoundError(Exception):
    pass


class StockConflictError(Exception):
    """Число в базе уже не то, от которого считали правку: его поменяли в другом окне."""

    def __init__(self, current: int):
        super().__init__(f"Stock was changed elsewhere, now {current}")
        self.current = current


def _catalog_sizes(product: Product) -> list[str]:
    """Размеры из карточки в порядке показа.

    Повторы выкидываем: остаток привязан к подписи, и две строки «M» в форме
    товара — это одна и та же клетка склада. Нет размеров — одна «пустая» клетка.
    """
    labels = list(dict.fromkeys(size.label for size in product.sizes))
    return labels or [NO_SIZE]


def _cover(product: Product) -> str | None:
    """Фото для списка: основное, а если его нет — первое, кроме таблицы размеров."""
    for image in product.images:
        if image.role == "main":
            return image.filename
    for image in product.images:
        if image.role != "sizechart":
            return image.filename
    return None


class StockService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def _load_product(self, product_id: int) -> Product | None:
        result = await self.db.execute(
            select(Product).where(Product.id == product_id).options(selectinload(Product.sizes))
        )
        return result.scalar_one_or_none()

    async def list_all(self) -> list[dict]:
        """Все товары в порядке каталога, у каждого — количество по размерам.

        Скрытые с витрины тоже здесь: вещи от этого со склада никуда не деваются.
        """
        result = await self.db.execute(
            select(Product)
            .options(selectinload(Product.images), selectinload(Product.sizes))
            .order_by(Product.sort_order, Product.id)
        )
        products = list(result.scalars().all())

        stock: dict[int, dict[str, int]] = defaultdict(dict)
        for row in (await self.db.execute(select(StockItem))).scalars():
            stock[row.product_id][row.size] = row.quantity

        items = []
        for product in products:
            counts = stock.get(product.id, {})
            labels = _catalog_sizes(product)
            sizes = [
                {"size": label, "quantity": counts.get(label, 0), "in_catalog": True}
                for label in labels
            ]
            # Размер убрали из карточки, а вещи остались — показываем, пока их не обнулят.
            # Нули не показываем: строка с нулём ничего не значит
            sizes += [
                {"size": label, "quantity": quantity, "in_catalog": False}
                for label, quantity in sorted(counts.items())
                if label not in labels and quantity > 0
            ]
            items.append({
                "product_id": product.id,
                "collection_id": product.collection_id,
                "name": product.name,
                "slug": product.slug,
                "color": product.color,
                "is_hidden": product.is_hidden,
                "image": _cover(product),
                "sizes": sizes,
            })
        return items

    async def set_quantity(self, product_id: int, size: str, quantity: int, expected: int | None = None) -> dict:
        """Ставит количество одного размера. Строки нет — заводит её.

        expected — число, которое видел тот, кто правит. Если в базе уже другое,
        ничего не меняем и поднимаем StockConflictError с текущим числом.
        """
        product = await self._load_product(product_id)
        if product is None:
            raise StockProductNotFoundError(f"Product id={product_id} not found")

        labels = _catalog_sizes(product)
        if size not in labels:
            # Убранный из карточки размер править можно — но только тот, где уже
            # что-то числится: иначе сюда можно было бы записать любую подпись
            existing = await self.db.get(StockItem, (product_id, size))
            if existing is None:
                raise StockSizeNotFoundError(f"Product id={product_id} has no size {size!r}")

        # Одним запросом «вставь или обнови»: два почти одновременных клика по
        # ещё пустой клетке иначе оба пытались бы вставить строку, и второй падал.
        # Проверка expected — в том же запросе, а не отдельным чтением перед ним:
        # между чтением и записью успела бы проскочить чужая правка.
        # Совпадение с новым числом — тоже успех: это повтор уже прошедшего запроса.
        # Строки ещё нет — значит, клетку никто не трогал и в ней 0: вставляем как есть
        statement = insert(StockItem).values(product_id=product_id, size=size, quantity=quantity)
        statement = statement.on_conflict_do_update(
            index_elements=[StockItem.product_id, StockItem.size],
            set_={"quantity": statement.excluded.quantity},
            where=None if expected is None else StockItem.quantity.in_([expected, quantity]),
        ).returning(StockItem.quantity)
        written = (await self.db.execute(statement)).first()
        if written is None:
            current = (await self.db.execute(
                select(StockItem.quantity).where(StockItem.product_id == product_id, StockItem.size == size)
            )).scalar_one()
            await self.db.rollback()
            raise StockConflictError(current)

        await self.db.commit()
        return {"size": size, "quantity": quantity, "in_catalog": size in labels}
