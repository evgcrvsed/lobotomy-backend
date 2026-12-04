import logging
from contextlib import suppress
from datetime import date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models import Product, ProductView
from backend.services.stats_service import REPORT_TZ

logger = logging.getLogger("lobotomy")


class ProductViewService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def record(self, product_id: int) -> None:
        """+1 к сегодняшнему числу открытий товара.

        Одним запросом «вставь строку, а если она уже есть — прибавь»: сложение
        делает сама база. Прочитать число, прибавить в Python и записать обратно
        нельзя — два открытия в одну и ту же секунду прочли бы одно и то же
        значение, и одно из них потерялось бы.
        """
        today = datetime.now(ZoneInfo(REPORT_TZ)).date()
        stmt = insert(ProductView).values(product_id=product_id, day=today, views=1)
        stmt = stmt.on_conflict_do_update(
            index_elements=[ProductView.product_id, ProductView.day],
            # слева от «+» — число, которое уже лежит в строке
            set_={"views": ProductView.views + 1},
        )
        await self.db.execute(stmt)
        await self.db.commit()

    async def record_quietly(self, product_id: int) -> None:
        """То же, что record, но наружу не падает: счётчик не должен мешать
        человеку смотреть товар. Не посчитали — пишем в лог и идём дальше.

        После rollback все объекты этой сессии, загруженные раньше, читать уже
        нельзя (SQLAlchemy считает их устаревшими и полезет в базу за свежими,
        а в async это MissingGreenlet). Поэтому тот, кто зовёт, собирает свой
        ответ ДО вызова — см. get_product_by_slug в routers/products.py.
        """
        try:
            await self.record(product_id)
        except Exception as e:
            # откат сам упасть не должен, но обещание «наружу не падает» важнее
            with suppress(Exception):
                await self.db.rollback()
            # Одной строкой, без трейсбека: если база сломается надолго, сюда придёт
            # каждое открытие карточки, и простыни в сто строк утопили бы весь лог.
            # Первой строки ошибки хватает — в ней причина; дальше идёт текст запроса
            reason = (str(e).splitlines() or [""])[0]
            logger.warning("просмотр товара id=%s не посчитан: %s: %s", product_id, type(e).__name__, reason)

    async def stats(self, date_from: date, date_to: date) -> dict:
        """Открытия карточек за период: по строке на товар, включая те, что не открывали.

        Границы приходят уже проверенными — см. resolve_period. Пересчитывать дни
        в часовой пояс отчёта тут не нужно: day уже записан местной датой.
        """
        views = func.coalesce(func.sum(ProductView.views), 0)
        rows = await self.db.execute(
            select(Product.id, Product.name, Product.color, views.label("views"))
            .select_from(Product)
            # Период — в условии соединения, а не в WHERE: иначе товары без открытий
            # за эти дни выпали бы из списка, а «ни разу не открыли» — тоже ответ
            .outerjoin(
                ProductView,
                and_(
                    ProductView.product_id == Product.id,
                    ProductView.day >= date_from,
                    ProductView.day <= date_to,
                ),
            )
            .group_by(Product.id)
            # при равных числах — в порядке каталога, чтобы список не прыгал
            .order_by(views.desc(), Product.sort_order, Product.id)
        )
        return {
            "date_from": date_from,
            "date_to": date_to,
            "products": [
                {"product_id": product_id, "name": name, "color": color, "views": count}
                for product_id, name, color, count in rows
            ],
        }
