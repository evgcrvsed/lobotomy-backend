from backend.models.base import Base
from backend.models.collection import Collection
from backend.models.delivery_method import DeliveryMethod
from backend.models.email_send_log import EmailSendLog
from backend.models.export_job import ExportJob
from backend.models.login_code import LoginCode
from backend.models.order import Order, OrderItem
from backend.models.order_sheet_track import OrderSheetTrack
from backend.models.order_track_notice import OrderTrackNotice
from backend.models.payment import PaymentAttempt, PaymentNotification, holding_attempt
from backend.models.product import Product
from backend.models.product_image import ProductImage
from backend.models.product_size import ProductSize
from backend.models.product_view import ProductView
from backend.models.promo_code import PromoCode
from backend.models.site_setting import SiteSetting
from backend.models.stock_item import StockItem
from backend.models.user import User
from backend.models.visit import Visit

from sqlalchemy.orm import column_property

# Банк заблокировал деньги покупателя и ждёт, пока магазин подтвердит списание
# в кабинете Т-Банка (так приходят Долями). Статус заказа при этом pending, но
# «ожидает оплаты» — неправда: покупатель заплатил. Считается подзапросом при
# каждой загрузке заказа — списки не надо догружать попытками.
# Объявлено здесь, а не в order.py: нужны обе модели, а импорт друг друга
# между order.py и payment.py был бы круговым
#
# expire_on_flush=False обязательно: по умолчанию SQLAlchemy сбрасывает такие
# вычисляемые поля после любого сохранения заказа и потом лезет за ними ленивой
# подгрузкой — а в async это MissingGreenlet и 500 на «отметить оплаченным»,
# правке заказа и т. п. Попытки оплаты в тех же запросах не меняются, так что
# значение не устаревает
Order.awaiting_confirmation = column_property(
    holding_attempt(Order.id).correlate_except(PaymentAttempt).exists(),
    expire_on_flush=False,
)

__all__ = [
    "Base",
    "Collection",
    "DeliveryMethod",
    "EmailSendLog",
    "ExportJob",
    "LoginCode",
    "Order",
    "OrderItem",
    "OrderSheetTrack",
    "OrderTrackNotice",
    "PaymentAttempt",
    "PaymentNotification",
    "holding_attempt",
    "Product",
    "ProductImage",
    "ProductSize",
    "ProductView",
    "PromoCode",
    "SiteSetting",
    "StockItem",
    "User",
    "Visit",
]
