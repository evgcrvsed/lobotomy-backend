from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.config import settings
from backend.models import Collection, OrderItem, Product, ProductImage, ProductSize
from backend.schemas.product import ProductCreate
from backend.services.slugs import slugify


class CollectionNotFoundError(Exception):
    pass


class ProductInOrdersError(Exception):
    pass


class ProductService:
    def __init__(self, db: AsyncSession):
        self.db = db

    # Шаг между соседними товарами: оставляет место, чтобы вставить
    # новый товар между двумя существующими без перенумерации
    SORT_STEP = 10

    async def list_all(self) -> list[Product]:
        result = await self.db.execute(
            select(Product)
            .options(selectinload(Product.images), selectinload(Product.sizes))
            # id вторым ключом: при равных номерах порядок остаётся стабильным
            .order_by(Product.sort_order, Product.id)
        )
        return list(result.scalars().all())

    async def _next_sort_order(self) -> int:
        """Номер для товара, который встаёт в конец каталога."""
        result = await self.db.execute(select(func.max(Product.sort_order)))
        return (result.scalar() or 0) + self.SORT_STEP

    async def get_by_id(self, product_id: int) -> Product | None:
        result = await self.db.execute(
            select(Product)
            .where(Product.id == product_id)
            .options(selectinload(Product.images), selectinload(Product.sizes))
        )
        return result.scalar_one_or_none()

    async def get_by_slug(self, slug: str) -> Product | None:
        result = await self.db.execute(
            select(Product)
            .where(Product.slug == slug)
            .options(selectinload(Product.images), selectinload(Product.sizes))
        )
        return result.scalar_one_or_none()

    async def _unique_slug(self, data: ProductCreate, exclude_id: int | None = None) -> str:
        """Slug из поля формы (или из названия), с суффиксом при совпадениях."""
        base = slugify(data.slug or data.name)
        slug = base
        n = 2
        while True:
            query = select(Product.id).where(Product.slug == slug)
            if exclude_id is not None:
                query = query.where(Product.id != exclude_id)
            result = await self.db.execute(query)
            if result.first() is None:
                return slug
            slug = f"{base}-{n}"
            n += 1

    def _add_sizes(self, product_id: int, data: ProductCreate) -> None:
        columns = set(data.size_columns)
        for i, size in enumerate(data.sizes):
            self.db.add(ProductSize(
                product_id=product_id,
                label=size.label,
                # столбец могли удалить в той же форме — замеры под ним не храним,
                # иначе в базе накапливались бы ключи, которых нет в шапке
                measurements={k: v for k, v in size.measurements.items() if k in columns},
                sort_order=i + 1,
            ))

    async def create(self, data: ProductCreate) -> Product:
        collection = await self.db.get(Collection, data.collection_id)
        if collection is None:
            raise CollectionNotFoundError(f"Collection id={data.collection_id} not found")

        product = Product(
            collection_id=data.collection_id,
            name=data.name,
            slug=await self._unique_slug(data),
            description=data.description,
            material=data.material,
            density=data.density,
            color=data.color,
            weight=data.weight,
            price=data.price,
            cost_price=data.cost_price,
            sort_order=data.sort_order if data.sort_order is not None else await self._next_sort_order(),
            is_hidden=data.is_hidden,
            size_columns=data.size_columns,
        )
        self.db.add(product)
        await self.db.flush()

        for img in data.images:
            self.db.add(ProductImage(
                product_id=product.id,
                filename=img.filename,
                role=img.role,
                sort_order=img.sort_order,
            ))
        self._add_sizes(product.id, data)

        await self.db.commit()
        return await self.get_by_id(product.id)

    async def _delete_unused_files(self, filenames: list[str]) -> None:
        """Удаляет с диска файлы, на которые больше не ссылается ни один товар."""
        candidates = set(filenames)
        if not candidates:
            return
        result = await self.db.execute(
            select(ProductImage.filename).where(ProductImage.filename.in_(candidates))
        )
        still_used = set(result.scalars().all())
        for name in candidates - still_used:
            (settings.static_dir / "images" / name).unlink(missing_ok=True)

    async def update(self, product_id: int, data: ProductCreate) -> Product | None:
        product = await self.get_by_id(product_id)
        if product is None:
            return None

        collection = await self.db.get(Collection, data.collection_id)
        if collection is None:
            raise CollectionNotFoundError(f"Collection id={data.collection_id} not found")

        old_filenames = [img.filename for img in product.images]

        product.collection_id = data.collection_id
        product.name = data.name
        product.slug = await self._unique_slug(data, exclude_id=product_id)
        product.description = data.description
        product.material = data.material
        product.density = data.density
        product.color = data.color
        product.weight = data.weight
        product.price = data.price
        product.cost_price = data.cost_price
        product.is_hidden = data.is_hidden
        product.size_columns = data.size_columns
        if data.sort_order is not None:
            product.sort_order = data.sort_order

        for img in list(product.images):
            await self.db.delete(img)
        for size in list(product.sizes):
            await self.db.delete(size)
        await self.db.flush()

        for img_data in data.images:
            self.db.add(ProductImage(
                product_id=product.id,
                filename=img_data.filename,
                role=img_data.role,
                sort_order=img_data.sort_order,
            ))
        self._add_sizes(product.id, data)

        await self.db.commit()
        await self._delete_unused_files(old_filenames)
        return await self.get_by_id(product_id)

    async def set_hidden(self, product_id: int, is_hidden: bool) -> Product | None:
        """Только флаг витрины — чтобы прятать товар из списка в админке,
        не гоняя туда-сюда всю форму со сборкой картинок и размерной сетки."""
        product = await self.get_by_id(product_id)
        if product is None:
            return None

        product.is_hidden = is_hidden
        await self.db.commit()
        return await self.get_by_id(product_id)

    async def delete(self, product_id: int) -> bool:
        product = await self.get_by_id(product_id)
        if product is None:
            return False

        # Позиция заказа ссылается на товар внешним ключом без ON DELETE, поэтому
        # удаление упирается в него и раньше падало пятисоткой. Считаем заказы сами,
        # чтобы объяснить причину. Заказ держит ссылку в любом статусе — брошенная
        # корзина тоже, её лишь помечают cancelled.
        result = await self.db.execute(
            select(func.count(func.distinct(OrderItem.order_id))).where(OrderItem.product_id == product_id)
        )
        orders_count = result.scalar_one()
        if orders_count:
            raise ProductInOrdersError(
                f"Товар есть в {orders_count} заказ(ах) — удалить нельзя. "
                f"Скройте его из каталога: карточка останется доступна по прямой ссылке"
            )

        filenames = [img.filename for img in product.images]
        await self.db.delete(product)
        await self.db.commit()
        await self._delete_unused_files(filenames)
        return True
