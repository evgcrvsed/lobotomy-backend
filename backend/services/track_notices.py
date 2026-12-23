"""Письма «появился трек-номер» для треков, перенесённых из Google-таблицы.

То же письмо, что уходит по кнопке в админке, но само: вписав трек в таблицу,
владелец в админку уже не заходит. Очередь — таблица order_track_notices, ставит
в неё перенос треков (sheets_tracks.py), разбирает воркер выгрузки.
"""

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.database import AsyncSessionLocal
from backend.models import Order, OrderTrackNotice
from backend.services.email_service import EmailSendError
from backend.services.order_service import OrderService

# Письмо имеет смысл, пока посылка в пути: вручённому или отменённому заказу не шлём
NOTICE_STATUSES = ("shipped", "ready")
# Не ушло — пробуем ещё раз через полчаса, и так сутки: за это время проходит
# и сбой почты, и дневной лимит Resend
RETRY_MINUTES = 30
MAX_ATTEMPTS = 48
# За один заход — не больше стольких писем: между заходами воркер смотрит,
# не нажали ли снова синхронизацию
BATCH = 20
# Resend принимает всего несколько запросов в секунду
SEND_DELAY_SECONDS = 0.6


async def queue_notices(db: AsyncSession, tracks: dict[int, str]) -> None:
    """Ставит письма в очередь ({id заказа: трек}). Коммит — на вызывающей стороне."""
    if not tracks:
        return
    statement = insert(OrderTrackNotice).values([
        {"order_id": order_id, "tracking_number": track, "attempts": 0, "tried_at": None}
        for order_id, track in tracks.items()
    ])
    await db.execute(statement.on_conflict_do_update(
        # прошлое письмо ещё не ушло, а трек уже другой — слать надо только новый
        index_elements=[OrderTrackNotice.order_id],
        set_={"tracking_number": statement.excluded.tracking_number, "attempts": 0, "tried_at": None},
    ))


async def send_due_notices() -> int:
    """Отправляет письма, которым пора. Возвращает, сколько ушло."""
    if not settings.resend_api_key:
        return 0  # почта выключена — письма подождут в очереди

    sent = 0
    async with AsyncSessionLocal() as db:
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=RETRY_MINUTES)
        due = (await db.execute(
            select(OrderTrackNotice, Order)
            .join(Order, Order.id == OrderTrackNotice.order_id)
            .where(or_(OrderTrackNotice.tried_at.is_(None), OrderTrackNotice.tried_at < cutoff))
            .order_by(OrderTrackNotice.attempts, OrderTrackNotice.order_id)
            .limit(BATCH)
        )).all()

        offline = False
        for notice, order in due:
            if order.status not in NOTICE_STATUSES or order.tracking_number != notice.tracking_number:
                # трек успели сменить или стереть, заказ вручили — письмо уже неправда
                await db.delete(notice)
                await db.commit()
                continue
            if not offline:
                try:
                    await OrderService(db).send_tracking_email(order, notice.tracking_number)
                except (EmailSendError, httpx.HTTPError) as e:
                    # сети нет — остальные письма ждали бы таймаута по очереди, откладываем все
                    offline = isinstance(e, httpx.HTTPError)
                    notice.attempts += 1
                    print(f"[sheets] заказ {order.number}: письмо с треком не ушло — {type(e).__name__}: {e}")
                else:
                    await db.delete(notice)
                    await db.commit()
                    sent += 1
                    await asyncio.sleep(SEND_DELAY_SECONDS)
                    continue
            if notice.attempts >= MAX_ATTEMPTS:
                print(f"[sheets] заказ {order.number}: письмо с треком так и не ушло, больше не пробуем")
                await db.delete(notice)
            else:
                notice.tried_at = datetime.now(timezone.utc)
            await db.commit()
    if sent:
        print(f"[sheets] писем с трек-номером отправлено: {sent}")
    return sent
