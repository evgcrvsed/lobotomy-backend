"""Подтверждение оплаты: по уведомлению Т-Банка и по сверке с ним напрямую.

Раньше оплата засчитывалась только вебхуком. 13.10.2026 это подвело: покупатель
оплатил через SberPay, в банке платёж CONFIRMED, а уведомления не пришло ни
одного — заказ висел неоплаченным, пока админ не отметил его руками. Повторная
оплата при этом падала: Init с тем же OrderId банк отклонял кодом 8
«Неверный статус транзакции» — заказ-то у него уже оплачен.

Теперь, если вебхук молчит, спрашиваем банк сами (GetState):
- при повторной оплате — до Init (check_existing_payments). Заодно отдаём
  ссылку на ещё живой платёж вместо нового: раньше каждое «оплатить» заводило
  в Т-Банке новый платёж, и в личном кабинете было не разобрать, какой оплачен;
- фоновым проходом по свежим неоплаченным попыткам (reconcile_due, воркер payments).

Обработка CONFIRMED одна на все пути — apply_confirmed, чтобы сверка суммы,
журнал и письмо покупателю не разъезжались между вебхуком и сверкой.
"""

import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.database import AsyncSessionLocal
from backend.models import Order, PaymentAttempt, holding_attempt
from backend.models.payment import AUTHORIZED_WINDOW
from backend.services.email_service import EmailNotConfiguredError, EmailSendError
from backend.services.order_service import OrderService
from backend.services.payment_log_service import PaymentLogService, log_safely
from backend.services.tinkoff_service import TinkoffError, get_state

# Заказ в этих статусах ещё ждёт денег. cancelled — тоже: его через час отменяет
# счётчик неоплаченных, а деньги могли прийти позже (mark_paid его поднимет)
UNPAID_STATUSES = ("pending", "cancelled")

# После этих статусов платёж уже не станет CONFIRMED — спрашивать дальше незачем
FINAL_BANK_STATUSES = {
    "REJECTED", "AUTH_FAIL", "CANCELED", "DEADLINE_EXPIRED",
    "REVERSED", "PARTIAL_REVERSED", "REFUNDED", "PARTIAL_REFUNDED",
}

RECONCILE_NOTE = "Сверка с банком (GetState): уведомление от Т-Банка не приходило"

# AUTHORIZED — деньги покупателя заблокированы, но не списаны: банк ждёт, пока
# магазин подтвердит списание в личном кабинете Т-Банка. Так проходят Долями:
# продавец подтверждает их руками, иногда через несколько дней. Холд живёт 3 дня
# (включая день оплаты) — пока он не кончился, заказ нельзя отменять по таймеру
AUTHORIZED_HINT = "деньги заблокированы, ждут подтверждения списания в кабинете Т-Банка (до 3 дней)"
# Сколько сверка присматривает за такой попыткой — AUTHORIZED_WINDOW (models/payment.py):
# столько же попытка держит заказ от отмены по таймеру

# Свежую попытку фоновый проход не трогает: обычно вебхук приходит за секунды,
# пусть засчитывает он. Иначе сверка и вебхук гоняются, и письмо может уйти дважды
MIN_ATTEMPT_AGE = timedelta(minutes=3)
# Первый час проверяем каждый проход — платят обычно сразу. Дальше ссылка ещё
# живёт (до суток), но по ней платят редко — хватит раза в полчаса
FRESH_ATTEMPT_AGE = timedelta(hours=1)
STALE_RECHECK = timedelta(minutes=30)
BATCH_LIMIT = 20
REQUEST_DELAY_SECONDS = 0.5

# Когда какой платёж проверяли — в памяти процесса, а не в базе. После рестарта
# воркера каждый проверится лишний раз, это дёшево; зато без новой колонки
_checked_at: dict[str, datetime] = {}
_finished: set[str] = set()
# Последний статус платежа в банке — чтобы писать в лог только перемены,
# а не одно и то же каждые две минуты
_last_status: dict[str, str] = {}


async def apply_confirmed(
    db: AsyncSession,
    payload: dict,
    order: Order | None,
    *,
    ip: str | None,
    source: str | None = None,
) -> bool:
    """Засчитывает CONFIRMED: заказ — в оплаченные, запись в журнал, письмо покупателю.

    payload — уведомление Т-Банка или ответ GetState: нужные поля у них общие
    (OrderId, PaymentId, Amount, Status). source — откуда узнали об оплате,
    если не из вебхука; попадёт в примечание журнала. True — оплату засчитали.
    """
    service = OrderService(db)
    log = PaymentLogService(db)
    tag = "[reconcile]" if source else "[webhook]"

    number = str(payload["OrderId"]) if payload.get("OrderId") is not None else None
    amount = payload.get("Amount")
    payment_id = str(payload["PaymentId"]) if payload.get("PaymentId") else None
    # до mark_paid: он идемпотентен и на уже оплаченном заказе вернёт True,
    # не сверяя сумму, — без этой отметки повтор не отличить от первой оплаты
    was_paid = order is not None and order.status in ("paid", "shipped")

    ok = await service.mark_paid(
        number=number,
        payment_id=payment_id,
        amount_kopecks=int(amount) if amount is not None else None,
    )

    notes = [source] if source else []
    if not ok:
        # заказ не найден или сумма разошлась — причина остаётся в БД,
        # а не только в логах контейнера, которые живут до пересоздания
        reason = (
            "Заказ не найден"
            if order is None
            else f"Сумма не совпала: пришло {amount} коп., в заказе {order.total * 100} коп."
        )
        notes.append(reason)
        print(f"{tag} не удалось подтвердить заказ {number}: {reason}")
    elif was_paid:
        notes.append("Повторное уведомление — заказ уже был оплачен")
    # сверяем сумму всегда, даже когда заказ приняли: у оплаченного заказа
    # mark_paid её не смотрит, и расхождение осталось бы незамеченным
    if order is not None and amount is not None and str(amount).isdigit():
        if int(amount) != order.total * 100:
            notes.append(
                f"Сумма уведомления {int(amount) / 100:.2f} ₽ не сходится "
                f"с текущей суммой заказа {order.total} ₽"
            )
    note = "; ".join(notes) or None
    await log_safely(db, log.record_notification(
        payload, signature_ok=True, order=order, accepted=ok, note=note, ip=ip,
    ))
    if not ok:
        # Банк деньги списал — попытка больше не «ждёт подтверждения», даже если
        # мы оплату не засчитали. Иначе заказ с authorized-попыткой завис бы:
        # таймер его не отменяет, а ручная отметка оплаты для него запрещена
        await log_safely(db, log.confirm_attempt(payment_id, status="mismatch"))
        return False

    await log_safely(db, log.confirm_attempt(payment_id))
    if source and not was_paid:
        print(f"{tag} заказ {number} оплачен (платёж {payment_id}), хотя уведомления от банка не было")
    # Письмо с номером заказа. Пробуем и на повторных уведомлениях:
    # дубля не будет из-за отметки confirmation_sent_at, зато если
    # в первый раз почта лежала — повтор станет второй попыткой.
    # Ошибка почты не должна валить обработку: иначе Т-Банк
    # не увидит "OK" и будет слать уведомление снова.
    try:
        order = await service.get_by_number(number)
        if order is not None and await service.send_confirmation(order):
            print(f"{tag} письмо о заказе {number} отправлено на {order.email}")
    except (EmailNotConfiguredError, EmailSendError) as e:
        print(f"{tag} заказ {number} оплачен, но письмо не ушло: {e}")
    # Уведомление в чат магазина — только о первой оплате, не о повторах банка.
    # Ошибки send_message глотает сам: ответ «OK» банку от Telegram не зависит
    if not was_paid:
        order = await service.get_by_number(number)
        if order is not None and await service.notify_paid(order):
            print(f"{tag} заказ {number}: уведомление в Telegram отправлено")
    return True


async def _fetch_state(payment_id: str, number: str) -> dict | None:
    """GetState без исключений: сверка — подстраховка, ломать из-за неё ничего нельзя."""
    _checked_at[payment_id] = datetime.now(timezone.utc)
    try:
        state = await get_state(payment_id)
    except TinkoffError as e:
        print(f"[reconcile] заказ {number}, платёж {payment_id}: не удалось спросить банк — {e}")
        return None

    status = state.get("Status")
    # Первая проверка и каждая смена статуса — в лог с номером заказа: по одному
    # «проверено N» не понять, какие заказы смотрели и что банк о них сказал
    previous = _last_status.get(payment_id)
    if status != previous:
        change = status if previous is None else f"{previous} → {status}"
        if status in FINAL_BANK_STATUSES:
            change += " — платёж закрыт, больше не проверяю"
        elif status == "AUTHORIZED":
            # Сами не засчитываем и Confirm не зовём: списание подтверждает магазин
            change += f" — {AUTHORIZED_HINT}"
        print(f"[reconcile] заказ {number}, платёж {payment_id}: {change}")
        _last_status[payment_id] = status

    if status in FINAL_BANK_STATUSES:
        _finished.add(payment_id)
    return state


async def apply_bank_status(db: AsyncSession, payment_id: str | None, status: str | None) -> None:
    """Отражает у попытки оплаты статус банка, который ещё не оплата.

    AUTHORIZED: попытка становится authorized, и заказ перестаёт отменяться по
    таймеру (см. OrderService._expire_stale_pending). Если таймер успел его
    отменить — возвращаем в pending: деньги-то покупатель внёс. Повтор AUTHORIZED
    (банк шлёт уведомления повторно) тоже чинит такой заказ — на случай, если
    таймер отменил его одновременно с первым уведомлением.
    Финальный статус закрывает попытку: authorized → released (холд снят),
    new → closed. Обе — навсегда: уведомления приходят не по порядку, и
    запоздавший AUTHORIZED после закрытия не должен снова заморозить заказ.

    CONFIRMED сюда не приходит — его засчитывает apply_confirmed.
    """
    if not payment_id or not status:
        return
    result = await db.execute(select(PaymentAttempt).where(PaymentAttempt.payment_id == payment_id))
    attempt = result.scalars().first()
    if attempt is None:
        return

    if status == "AUTHORIZED" and attempt.status in ("new", "authorized"):
        attempt.status = "authorized"
        # сверка могла записать платёж в законченные — за холдом нужно следить
        _finished.discard(payment_id)
        # populate_existing: заказ мог лежать в сессии с прошлого чтения, а
        # таймер — отменить его уже после; решать надо по свежему статусу
        order = await db.get(Order, attempt.order_id, populate_existing=True)
        if order is not None and order.status == "cancelled":
            order.status = "pending"
            print(f"[payments] заказ {order.number} снова ждёт: {AUTHORIZED_HINT}")
        await db.commit()
    elif status in FINAL_BANK_STATUSES and attempt.status in ("new", "authorized"):
        attempt.status = "released" if attempt.status == "authorized" else "closed"
        await db.commit()


async def awaiting_confirmation(db: AsyncSession, order: Order) -> bool:
    """Есть ли у заказа оплата, которую банк заблокировал и ждёт подтверждения магазина.

    Запросом, а не order.awaiting_confirmation: тот загружен вместе с заказом,
    а попытку мог только что перевести в authorized check_existing_payments."""
    result = await db.execute(holding_attempt(order.id).limit(1))
    return result.first() is not None


async def _accept(db: AsyncSession, state: dict, order: Order) -> bool:
    """CONFIRMED из GetState — засчитываем, если он точно про этот заказ."""
    payment_id = str(state.get("PaymentId"))
    # повторно спрашивать не будем: принят — заказ уйдёт из выборки сам,
    # не принят — причина уже в журнале, и каждый проход дублировал бы её
    _finished.add(payment_id)
    if str(state.get("OrderId")) != order.number:
        print(f"[reconcile] платёж {payment_id} банк относит к заказу {state.get('OrderId')}, а не {order.number}")
        return False
    return await apply_confirmed(db, state, order, ip=None, source=RECONCILE_NOTE)


async def check_existing_payments(db: AsyncSession, order: Order) -> str | None:
    """Перед повторной оплатой спрашивает банк о платежах, которые уже заведены.

    Нашлась оплата — засчитывает её, и order становится paid. Иначе возвращает
    ссылку на платёж, который в банке ещё жив: покупатель продолжит его, а мы
    не заведём новый. None — живого нет, нужен новый Init.

    Ошибки банка не пробрасываем: не ответил — считаем, что о платеже ничего
    не знаем, и решение остаётся за Init.
    """
    if order.status not in UNPAID_STATUSES:
        return None

    result = await db.execute(
        select(PaymentAttempt)
        .where(
            PaymentAttempt.order_id == order.id,
            PaymentAttempt.status.in_(("new", "authorized")),
            PaymentAttempt.payment_id.is_not(None),
        )
        .order_by(PaymentAttempt.id.desc())
    )
    live_url = None
    # Смотрим все, а не до первой живой: оплатить могли и по старой ссылке
    for attempt in list(result.scalars()):
        state = await _fetch_state(attempt.payment_id, order.number)
        if state is None:
            continue
        status = state.get("Status")
        if status == "CONFIRMED":
            if await _accept(db, state, order):
                return None
            continue
        await apply_bank_status(db, attempt.payment_id, status)
        if (
            live_url is None
            and status not in FINAL_BANK_STATUSES
            # по заблокированному платежу платить уже нечего — ждём магазин
            and status != "AUTHORIZED"
            and attempt.payment_url
            # админ мог поправить заказ — по старой ссылке ушла бы старая сумма,
            # и оплату потом не засчитали бы из-за расхождения
            and attempt.amount == order.total
        ):
            live_url = attempt.payment_url
    return live_url


def _is_due(payment_id: str, created_at: datetime, now: datetime) -> bool:
    if payment_id in _finished:
        return False
    last = _checked_at.get(payment_id)
    if last is None or now - created_at < FRESH_ATTEMPT_AGE:
        return True
    return now - last >= STALE_RECHECK


async def reconcile_due() -> dict:
    """Один проход: свежие неоплаченные попытки, о которых банк мог промолчать."""
    if not settings.tinkoff_terminal_key:
        return {"skipped": "не настроена оплата"}

    now = datetime.now(timezone.utc)
    checked = 0
    confirmed = 0
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(PaymentAttempt.payment_id, PaymentAttempt.created_at, Order.number)
            .join(Order, Order.id == PaymentAttempt.order_id)
            .where(
                PaymentAttempt.payment_id.is_not(None),
                PaymentAttempt.created_at < now - MIN_ATTEMPT_AGE,
                or_(
                    and_(
                        PaymentAttempt.status == "new",
                        PaymentAttempt.created_at > now - timedelta(hours=settings.payment_reconcile_window_hours),
                    ),
                    # заблокированные ждут магазин дольше суток — следим, пока жив холд
                    and_(
                        PaymentAttempt.status == "authorized",
                        PaymentAttempt.created_at > now - AUTHORIZED_WINDOW,
                    ),
                ),
                Order.status.in_(UNPAID_STATUSES),
            )
            .order_by(PaymentAttempt.created_at.desc())
        )
        rows = list(result)

        # из выборки выпавшие (оплачены, вышли из окна) больше не нужны — память не копим
        alive = {row.payment_id for row in rows}
        for payment_id in list(_checked_at):
            if payment_id not in alive:
                del _checked_at[payment_id]
                _last_status.pop(payment_id, None)
        _finished.intersection_update(alive)

        due = [row for row in rows if _is_due(row.payment_id, row.created_at, now)][:BATCH_LIMIT]
        for i, (payment_id, _, number) in enumerate(due):
            if i:
                await asyncio.sleep(REQUEST_DELAY_SECONDS)
            checked += 1
            state = await _fetch_state(payment_id, number)
            if state is None:
                continue
            if state.get("Status") != "CONFIRMED":
                await apply_bank_status(db, payment_id, state.get("Status"))
                continue
            order = await OrderService(db).get_by_number(number)
            if order is None or order.status not in UNPAID_STATUSES:
                # пока спрашивали банк, заказ успели оплатить другим путём
                continue
            if await _accept(db, state, order):
                confirmed += 1

    return {"checked": checked, "confirmed": confirmed}


async def poll_forever() -> None:
    """Фоновый цикл сверки — живёт в воркере payments до остановки."""
    print(
        f"[reconcile] сверка оплат с Т-Банком включена: проход раз в "
        f"{settings.payment_reconcile_interval_seconds} с, попытки не старше "
        f"{settings.payment_reconcile_window_hours} ч"
    )
    while True:
        try:
            stats = await reconcile_due()
            # Проход раз в пару минут — пустые в лог не пишем, иначе он утонет.
            # Что сверка жива, видно по строкам «проверено» при каждой новой оплате;
            # какие заказы и с каким статусом — по строкам из _fetch_state
            if stats.get("skipped"):
                print(f"[reconcile] проход пропущен: {stats['skipped']}")
            elif stats.get("checked"):
                print(f"[reconcile] проверено {stats['checked']}, засчитано {stats['confirmed']}")
        except asyncio.CancelledError:
            raise
        except Exception as e:  # цикл не должен умирать от разовой ошибки
            print(f"[reconcile] сбой сверки: {e}")
        await asyncio.sleep(settings.payment_reconcile_interval_seconds)
