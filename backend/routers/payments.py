from datetime import date
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import PlainTextResponse
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import get_db
from backend.models import User
from backend.models import Order
from backend.schemas.order import (
    OrderAdminResponse,
    OrderAdminUpdate,
    OrderCreate,
    OrderCreated,
    OrderManualPayment,
    OrderPaymentsResponse,
    OrderResponse,
    OrderTrackingUpdate,
    RevenueStats,
)
from backend.services.auth_service import client_ip, get_current_admin, get_current_user, get_optional_user
from backend.services.cdek_service import CdekError
from backend.services.cdek_sync import notify_ready, sync_order
from backend.services.email_service import EmailNotConfiguredError, EmailSendError
from backend.services.order_service import OrderError, OrderService
from backend.services.payment_log_service import PaymentLogService, log_safely
from backend.services.payment_reconcile import (
    AUTHORIZED_HINT,
    UNPAID_STATUSES,
    apply_bank_status,
    apply_confirmed,
    awaiting_confirmation,
    check_existing_payments,
)
from backend.services.stats_service import StatsError, StatsService, resolve_period
from backend.services.tinkoff_service import TinkoffError, init_payment, verify_notification

router = APIRouter(prefix="/api", tags=["orders"])

DbDep = Annotated[AsyncSession, Depends(get_db)]
admin_only = [Depends(get_current_admin)]


async def _start_payment(db: AsyncSession, order: Order) -> dict:
    """Создаёт платёж в Т-Банке и записывает попытку в журнал."""
    log = PaymentLogService(db)
    try:
        payment = await init_payment(order=order, description=f"Заказ {order.number}")
    except TinkoffError as e:
        # отказ банка тоже в журнал: иначе о неудавшейся оплате не останется следа
        await log_safely(db, log.record_attempt(order, payment_id=None, error=e.for_log))
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))

    # в заказе — последняя попытка (ей платить), полная история в payment_attempts
    order.tinkoff_payment_id = str(payment.get("PaymentId"))
    await db.commit()
    await log_safely(db, log.record_attempt(
        order, payment_id=order.tinkoff_payment_id, payment_url=payment.get("PaymentURL"),
    ))
    return payment


async def _admin_views(db: AsyncSession, orders: list[Order]) -> list[OrderAdminResponse]:
    """Заказы в том виде, в каком их показывает админка: с контактами покупателя.

    Контакты лежат в профиле, а не в заказе, поэтому дочитываются отдельным запросом —
    одним на весь список. Этим видом отвечают все админские эндпоинты, а не только
    список: страница подменяет заказ ответом сервера, и без контактов в ответе
    они пропадали бы с экрана после любого действия (сохранили трек — и нет их).
    """
    contacts = await OrderService(db).buyer_contacts(orders)
    views = []
    for order in orders:
        contact_tg, contact_vk = contacts.get(order.user_id, (None, None))
        view = OrderAdminResponse.model_validate(order)
        views.append(view.model_copy(update={"contact_tg": contact_tg, "contact_vk": contact_vk}))
    return views


async def _admin_view(db: AsyncSession, order: Order) -> OrderAdminResponse:
    return (await _admin_views(db, [order]))[0]


@router.post("/orders", response_model=OrderCreated, status_code=status.HTTP_201_CREATED)
async def create_order(
    data: OrderCreate,
    request: Request,
    db: DbDep,
    user: Annotated[User | None, Depends(get_optional_user)],
):
    service = OrderService(db)
    try:
        order = await service.create(data, user, ip=client_ip(request))
    except OrderError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    payment = await _start_payment(db, order)
    return {"number": order.number, "payment_url": payment["PaymentURL"]}


@router.post("/orders/{number}/pay", response_model=OrderCreated)
async def resume_payment(number: str, db: DbDep):
    service = OrderService(db)
    order = await service.get_by_number(number)
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Заказ не найден")

    # Сначала спрашиваем банк о платежах, заведённых раньше. Уведомление об оплате
    # может не прийти вовсе (13.10.2026, SberPay) — тогда заказ выглядит неоплаченным,
    # а новый Init банк отклоняет: «Неверный статус транзакции», заказ у него оплачен.
    # Отменённый тоже проверяем: деньги могли прийти уже после отмены по таймеру.
    live_url = None
    if order.status in UNPAID_STATUSES:
        live_url = await check_existing_payments(db, order)

    if order.status == "cancelled":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Заказ отменён — неоплаченные заказы живут час. Оформите новый",
        )
    if order.status != "pending":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Заказ уже оплачен")
    # Деньги уже заблокированы (Долями) — вторая оплата заблокировала бы их ещё раз
    if await awaiting_confirmation(db, order):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Оплата прошла и ждёт подтверждения магазином — платить ещё раз не нужно",
        )

    # Платёж в банке ещё жив — продолжаем его, а не заводим новый
    if live_url:
        return {"number": order.number, "payment_url": live_url}

    payment = await _start_payment(db, order)
    return {"number": order.number, "payment_url": payment["PaymentURL"]}


@router.post("/payments/tinkoff/webhook")
async def tinkoff_webhook(request: Request, db: DbDep):
    ip = client_ip(request)
    log = PaymentLogService(db)
    service = OrderService(db)

    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001 — тело может быть каким угодно
        payload = None
    if not isinstance(payload, dict):
        # разобрать нечего, но сам факт обращения фиксируем: пригодится,
        # если кто-то будет ломиться на вебхук с мусором
        await log_safely(db, log.record_notification(
            {}, signature_ok=False, order=None, accepted=False,
            note="Тело уведомления не разобрать", ip=ip,
        ))
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Bad payload")

    number = str(payload["OrderId"]) if payload.get("OrderId") is not None else None
    order = await service.get_by_number(number) if number else None

    if not verify_notification(payload):
        await log_safely(db, log.record_notification(
            payload, signature_ok=False, order=order, accepted=False,
            note="Подпись не сошлась", ip=ip,
        ))
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Bad signature")

    # CONFIRMED — оплата прошла (одностадийная схема)
    if payload.get("Status") == "CONFIRMED":
        await apply_confirmed(db, payload, order, ip=ip)
    else:
        # REJECTED, REFUNDED и прочее оплатой не считаем, но записываем:
        # в споре важно видеть, что банк платёж отклонил, а не «ничего не приходило»
        bank_status = payload.get("Status")
        note = f"Статус {bank_status} — не оплата"
        if bank_status == "AUTHORIZED":
            note = f"Статус AUTHORIZED — {AUTHORIZED_HINT}"
        await log_safely(db, log.record_notification(
            payload, signature_ok=True, order=order, accepted=False, note=note, ip=ip,
        ))
        # AUTHORIZED держит заказ от отмены по таймеру, пока магазин не подтвердит списание
        payment_id = payload.get("PaymentId")
        await apply_bank_status(db, str(payment_id) if payment_id else None, bank_status)
    # Т-Банк ждёт именно тело "OK", иначе будет повторять уведомление
    return PlainTextResponse("OK")


@router.get("/orders/track/{number}", response_model=OrderResponse)
async def track_order(number: str, db: DbDep):
    order = await OrderService(db).get_by_number(number)
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Заказ не найден")
    # привязанные к аккаунту заказы через публичный трек не показываем
    if order.user_id is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Этот заказ привязан к аккаунту — войдите, чтобы посмотреть его в профиле",
        )
    return order


@router.get("/orders/my", response_model=list[OrderResponse])
async def my_orders(db: DbDep, user: Annotated[User, Depends(get_current_user)]):
    return await OrderService(db).list_for_user(user)


@router.get("/orders", response_model=list[OrderAdminResponse], dependencies=admin_only)
async def all_orders(db: DbDep, search: str | None = None):
    """Заказы для админской страницы.

    Без поиска — только те, с которыми есть работа. Вручённые и отменённые
    достаются поиском по номеру, ФИО, почте или телефону.
    """
    service = OrderService(db)
    if search is not None and search.strip():
        return await _admin_views(db, await service.search(search))
    return await _admin_views(db, await service.list_active())


@router.get("/orders/stats", response_model=RevenueStats, dependencies=admin_only)
async def orders_stats(
    db: DbDep,
    date_from: date | None = None,
    date_to: date | None = None,
):
    """Заработок за период — для диаграммы в админке.

    Период задаётся датами включительно; по умолчанию — последний месяц.
    Маршрут объявлен до /orders/{number}, иначе «stats» уйдёт туда как номер заказа.
    """
    try:
        date_from, date_to = resolve_period(date_from, date_to)
    except StatsError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return await StatsService(db).revenue(date_from, date_to)


# Заказ для карточки в админке: то же, что "/orders/{number}", плюс контакты
# покупателя из профиля. Отдельный адрес, а не «лишние поля, если спросил админ» —
# как у товаров ("/products/admin/{id}"): публичный ответ одинаков для всех,
# и чужие контакты в него не протекут.
@router.get("/orders/admin/{number}", response_model=OrderAdminResponse, dependencies=admin_only)
async def get_order_for_admin(number: str, db: DbDep):
    order = await OrderService(db).get_by_number(number)
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Заказ не найден")
    return await _admin_view(db, order)


@router.patch("/orders/{number}", response_model=OrderAdminResponse, dependencies=admin_only)
async def admin_update_order(number: str, data: OrderAdminUpdate, db: DbDep):
    """Правка заказа админом — если покупатель ошибся в адресе или размере."""
    try:
        order = await OrderService(db).admin_update(number, data)
    except OrderError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Заказ не найден")
    return await _admin_view(db, order)


@router.post("/orders/{number}/mark-paid", response_model=OrderAdminResponse, dependencies=admin_only)
async def mark_order_paid(number: str, data: OrderManualPayment, db: DbDep):
    """Отметить заказ оплаченным вручную — когда деньги пришли переводом на карту."""
    service = OrderService(db)
    try:
        order = await service.mark_paid_manually(number)
    except OrderError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Заказ не найден")

    # без записи в журнале заказ выглядел бы оплаченным без единого уведомления банка
    await log_safely(db, PaymentLogService(db).record_manual(order, data.note))
    await service.notify_paid(order, manual=True)
    return await _admin_view(db, order)


@router.delete("/orders/{number}", status_code=status.HTTP_204_NO_CONTENT, dependencies=admin_only)
async def delete_order(number: str, db: DbDep):
    """Полное удаление заказа — вместе с позициями и журналом оплаты.

    Восстановить нечем: журнал уходит вместе с заказом, и следа об оплате
    не останется. Спрашивать подтверждение — задача админки.
    """
    deleted = await OrderService(db).delete(number)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Заказ не найден")


@router.patch("/orders/{number}/tracking", response_model=OrderAdminResponse, dependencies=admin_only)
async def set_tracking(number: str, data: OrderTrackingUpdate, db: DbDep):
    order = await OrderService(db).set_tracking(number, (data.tracking_number or "").strip())
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Заказ не найден")
    return await _admin_view(db, order)


@router.post("/orders/{number}/tracking-email", status_code=status.HTTP_204_NO_CONTENT, dependencies=admin_only)
async def send_tracking_email(number: str, data: OrderTrackingUpdate, db: DbDep):
    """Письмо покупателю с трек-номером — по кнопке в админке.

    Ничего не сохраняет и не проверяет: трек берётся из тела запроса (то, что
    сейчас в поле), заказ не меняется. Отметки об отправке нет — письмо можно
    послать ещё раз, если трек поменялся или покупатель его не увидел.
    """
    service = OrderService(db)
    order = await service.get_by_number(number)
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Заказ не найден")

    try:
        await service.send_tracking_email(order, (data.tracking_number or "").strip())
    except EmailNotConfiguredError as e:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e))
    except EmailSendError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))


@router.delete("/orders/{number}/items/{item_id}", response_model=OrderAdminResponse, dependencies=admin_only)
async def remove_order_item(number: str, item_id: int, db: DbDep):
    """Убрать одну вещь из заказа. Сам заказ остаётся — для него своя кнопка.

    Отдаём заказ целиком: у него пересчитались суммы, и странице проще
    показать новый итог, чем собирать его самой.
    """
    try:
        order = await OrderService(db).remove_item(number, item_id)
    except OrderError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Заказ не найден")
    return await _admin_view(db, order)


@router.get("/orders/{number}/payments", response_model=OrderPaymentsResponse, dependencies=admin_only)
async def order_payments(number: str, db: DbDep):
    """Всё, что известно об оплате заказа — для ручной сверки с личным кабинетом банка."""
    order = await OrderService(db).get_by_number(number)
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Заказ не найден")

    attempts, notifications = await PaymentLogService(db).for_order(order)
    return {
        "number": order.number,
        "status": order.status,
        "total": order.total,
        "paid_at": order.paid_at,
        "tinkoff_payment_id": order.tinkoff_payment_id,
        "attempts": attempts,
        "notifications": notifications,
    }


@router.post("/orders/{number}/cdek-sync", response_model=OrderAdminResponse, dependencies=admin_only)
async def sync_cdek(number: str, db: DbDep):
    """Спросить у СДЭК статус прямо сейчас, не дожидаясь фонового опроса."""
    service = OrderService(db)
    order = await service.get_by_number(number)
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Заказ не найден")
    if not order.tracking_number:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="У заказа нет трек-номера")

    try:
        async with httpx.AsyncClient(timeout=25) as client:
            await sync_order(order, client)
    except CdekError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))

    # стал ready — покупателю письмо «можно забирать»; сбой почты кнопку не ломает
    await notify_ready(db, order)
    await db.commit()
    await db.refresh(order, attribute_names=["items"])
    return await _admin_view(db, order)


@router.get("/orders/{number}", response_model=OrderResponse)
async def get_order(
    number: str,
    db: DbDep,
    user: Annotated[User | None, Depends(get_optional_user)],
):
    order = await OrderService(db).get_by_number(number)
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Заказ не найден")
    # Чужой привязанный заказ не отдаём; гостевой (user_id пустой) — публичный по номеру.
    # Админа пускаем к любому: номер заказа в списке админки ведёт на эту же страницу
    # заказа, а после входа покупателя заказ перестаёт быть гостевым (claim_guest_orders).
    # У карточки редактирования свой адрес — "/orders/admin/{number}", с контактами
    is_admin = user is not None and user.is_admin
    if order.user_id is not None and not is_admin and (user is None or user.id != order.user_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Нет доступа к этому заказу")
    return order
