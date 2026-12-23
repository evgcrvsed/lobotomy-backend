"""Треки из Google-таблицы — в заказы на сайте.

Владелец вписывает треки прямо в таблицу. Раньше выгрузка этого не знала:
столбец «Трек отправки» она заполняла с сайта, а там трека не было, — и
вписанное стиралось. Теперь каждая синхронизация сначала забирает треки из
таблицы в базу и только потом перекладывает листы.

Кто прав, если в таблице и на сайте разное, решает отметка OrderSheetTrack —
какой трек лежал в таблице после прошлой синхронизации:
  * в таблице новый трек, на сайте с тех пор ничего не меняли — берём из таблицы;
  * на сайте трек поменяли или стёрли, в таблице прежний — прав сайт;
  * поменяли и там и там (или отметки ещё нет, а треки разные) — прав сайт,
    о заказе пишем в итог синхронизации;
  * трек из таблицы стёрли — вернётся с сайта: удаляют трек только в админке.

Если понять ячейку нельзя (текст вместо трека, два разных трека у одного
заказа), заказ не трогаем, а вписанное в таблице оставляем как есть.

О каждом перенесённом треке покупателю уходит письмо — см. track_notices.py.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models import Order, OrderSheetTrack
from backend.services.order_service import apply_tracking
from backend.services.track_notices import NOTICE_STATUSES, queue_notices

# Трек — латиница, цифры и дефис; у СДЭК 11 цифр, у Почты 14 или вид RR123456789RU.
# Проверка нестрогая: отсеять «самовывоз», ссылку или обрывок, а не выучить форматы.
TRACK_RE = re.compile(r"(?=(?:.*\d){6})[A-Za-z0-9-]{8,40}")


def clean_track(value) -> str:
    """Трек без пробелов (в том числе неразрывных): «RR 123 456 789 RU» — то же самое."""
    return re.sub(r"[\s\u200b\ufeff]+", "", str(value or ""))


@dataclass
class TrackImport:
    """Что синхронизация решила про треки из таблицы."""

    # номер заказа -> трек, который берём из таблицы
    taken: dict[str, str] = field(default_factory=dict)
    # номер заказа -> (в таблице, на сайте): разные, остаётся трек с сайта
    site_wins: dict[str, tuple[str, str]] = field(default_factory=dict)
    # номер заказа -> что вписано: непонятно, в таблице оставляем как есть
    unclear: dict[str, list[str]] = field(default_factory=dict)

    def lines(self) -> list[str]:
        """Заказы, на которые надо посмотреть человеку, — по одному в строке."""
        return [
            *(f"{n}: в таблице {sheet}, на сайте {site} — оставлен трек с сайта"
              for n, (sheet, site) in self.site_wins.items()),
            *(f"{n}: не похоже на один трек ({' / '.join(values)}) — на сайт не перенесено"
              for n, values in self.unclear.items()),
        ]

    def summary(self) -> str:
        """Кусок итога для админки; пусто — сказать нечего."""
        parts = []
        if self.taken:
            parts.append(f"треков перенесено на сайт {len(self.taken)}")
        if self.site_wins or self.unclear:
            parts.append("проверьте треки: " + "; ".join(self.lines()))
        return ", ".join(parts)


def decide(number: str, in_sheet: Iterable[str], on_site: str | None, last: str | None, into: TrackImport) -> None:
    """Решает про один заказ. in_sheet — треки из всех его строк, со всех листов."""
    site, known = clean_track(on_site), clean_track(last)
    # У заказа из нескольких товаров строк несколько, а трек вписывают в одну:
    # новое — это то, чего не было ни в прошлой синхронизации, ни на сайте
    fresh: dict[str, str] = {}
    for value in in_sheet:
        track = clean_track(value)
        if track and track not in (site, known):
            fresh.setdefault(track, str(value).strip())
    if not fresh:
        return
    if len(fresh) > 1 or not TRACK_RE.fullmatch(next(iter(fresh))):
        into.unclear[number] = list(fresh.values())
        return
    track = next(iter(fresh))
    if site and site != known:
        into.site_wins[number] = (track, site)
    else:
        into.taken[number] = track


async def import_tracks(
    db: AsyncSession,
    in_sheet: dict[str, list[str]],
    statuses: tuple[str, ...],
    *,
    apply: bool = True,
) -> TrackImport:
    """Переносит треки из таблицы ({номер заказа: треки его строк}) в заказы.

    Берутся только заказы в статусах statuses — те, что выгружаются: неоплаченному
    или отменённому трек не ставим. apply=False — только посмотреть, без записи.
    Письма покупателям здесь только ставятся в очередь — той же транзакцией, что и треки.
    """
    result = TrackImport()
    if not in_sheet:
        return result
    query = (
        select(Order, OrderSheetTrack.tracking_number)
        .outerjoin(OrderSheetTrack, OrderSheetTrack.order_id == Order.id)
        .where(Order.number.in_(in_sheet), Order.status.in_(statuses))
        .order_by(Order.id)
    )
    if apply:
        # чтобы сохранение трека в админке не проскочило между чтением и записью
        query = query.with_for_update(of=Order)
    notices: dict[int, str] = {}
    for order, last in (await db.execute(query)).all():
        decide(order.number, in_sheet[order.number], order.tracking_number, last, result)
        if apply and order.number in result.taken:
            apply_tracking(order, result.taken[order.number])
            if order.status in NOTICE_STATUSES:
                notices[order.id] = result.taken[order.number]
    if apply:
        await queue_notices(db, notices)
        await db.commit()
    return result


async def remember_tracks(db: AsyncSession, written: dict[str, str]) -> None:
    """Запоминает, какие треки теперь лежат в таблице ({номер заказа: трек или ""}).

    Зовётся после удачной записи листов: сорвалась запись — отметки прежние.
    """
    if not written:
        return
    rows = await db.execute(select(Order.id, Order.number).where(Order.number.in_(written)))
    filled, emptied = [], []
    for order_id, number in rows.all():
        if written[number]:
            filled.append({"order_id": order_id, "tracking_number": written[number]})
        else:
            emptied.append(order_id)
    if emptied:
        await db.execute(delete(OrderSheetTrack).where(OrderSheetTrack.order_id.in_(emptied)))
    if filled:
        statement = insert(OrderSheetTrack).values(filled)
        await db.execute(statement.on_conflict_do_update(
            index_elements=[OrderSheetTrack.order_id],
            set_={"tracking_number": statement.excluded.tracking_number},
        ))
    await db.commit()
