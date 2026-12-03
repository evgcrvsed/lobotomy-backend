"""Синхронизация проданных позиций с Google-таблицей.

Лист — товар, строка — заказ, в котором этот товар купили. Нужно это не для
отчётности, а для работы: по листу владелец заказывает отшив и прямо в нём
ведёт отметку «Не пошито / Пошито».

Отсюда главное правило: выгрузка не переписывает лист вслепую, а сверяется
с ним. Отметка о пошиве (Status) и цвета, которыми владелец красит заказы,
переезжают к своей строке по ключу и никогда не затираются; строки, которых
в выгрузке уже нет, не удаляются, а сдвигаются вниз. Отметок «выгружено»
в базе нет: что уже в таблице, знает сама таблица.

Единственное, что уходит с листа товара, — заказ, который покупатель получил:
его строки вместе с отметками и цветами переезжают на лист «Выполненные»
(DONE_TITLE). Сначала они появляются там и только потом исчезают с листа товара.
Поэтому кнопку можно жать сколько угодно, и заказ от этого не задвоится.

Строки на листе товара идут по размеру, и между размерами лежит пустая строка:
лист читают, чтобы понять, сколько чего слать на отшив, и группы должны быть
видны глазами. На сводном листе та же роль у номера заказа — там рядом должны
стоять позиции одного человека.

Задачи ставит админка через таблицу export_jobs, забирает их отдельный процесс
(backend/workers/sheets.py). Здесь — и сборка строк, и цикл разбора очереди.
"""

import asyncio
import time
from collections import defaultdict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.config import settings
from backend.database import AsyncSessionLocal
from backend.models import DeliveryMethod, ExportJob, Order, Product
from backend.models.export_job import MESSAGE_LIMIT
from backend.services.sheets_service import GoogleSheet, sheet_title, size_sort_key
from backend.services.stats_service import REPORT_TZ

# Выгружаем то, за что деньги пришли: неоплаченные и брошенные заказы отшивать
# незачем. Тот же набор, что и у выручки в админке (stats_service.PAID_STATUSES).
EXPORTED_STATUSES = ("paid", "shipped", "ready", "delivered")

# Сводный лист для заказов, в которых больше одного товара. Лист товара отвечает
# на вопрос «сколько футболок слать на отшив» и потому получает только футболку;
# но заказ из футболки и шорт после этого виден лишь по кускам на разных листах.
# «Мультизаказ» собирает такой заказ целиком — чтобы было видно, что человеку
# уходит не одна вещь и посылку надо собрать из нескольких партий.
MULTI_ORDER_TITLE = "Мультизаказ"
MULTI_ORDER_MIN = 2  # с какого числа разных товаров заказ считается сборным

# Архив: заказы, которые покупатель уже получил. Им не место на листах товаров —
# там только то, что ещё в работе, — поэтому их строки уезжают сюда целиком,
# вместе с отметкой владельца и цветами (вырезали с листа товара — вставили здесь).
# «Получил» — это delivered: его ставит синхронизация СДЭК, когда посылку вручили
# или забрали из постамата. У заказов Почтой России и в СНГ этот статус сам
# не появляется, так что они остаются на листах товаров.
DONE_TITLE = "Выполненные"
DONE_STATUSES = ("delivered",)
# Status строки, которая попала в архив, ни разу не побывав на листе товара
# (заказ доехал между двумя выгрузками): владелец её не вёл — и мы не выдумываем
DONE_NEW_STATUS = ""


class SheetsNotConfigured(Exception):
    pass


class SheetsExportTimeout(Exception):
    pass


def spreadsheet_url() -> str | None:
    """Ссылка на саму таблицу — по ней в админке открывают выгрузку.

    Собираем из настройки, а не держим готовый адрес во фронтенде: id таблицы
    живёт в .env, таблицу пересоздают, и второй его экземпляр разъехался бы
    с первым молча.
    """
    if not settings.google_sheets_id:
        return None
    return f"https://docs.google.com/spreadsheets/d/{settings.google_sheets_id}/edit"


def configuration_problem() -> str | None:
    """Человеческая причина, по которой выгрузка невозможна. None — всё на месте."""
    if not settings.google_sheets_id:
        return "не задан GOOGLE_SHEETS_ID"
    if not settings.google_sheets_key_file.exists():
        return f"нет файла ключа {settings.google_sheets_key_file}"
    return None


def _address(order: Order) -> str:
    parts = [order.country, order.city, order.address, order.postal_code, order.pickup_point]
    return ", ".join(p for p in parts if p)


def _size_cell(size: str | None, qty: int) -> str:
    """Размер позиции. Количество дописываем сюда же — отдельного столбца нет.

    На ключ строки количество не влияет (см. size_group): доложили ещё одну
    футболку того же размера — это та же строка, а не новая.
    """
    size = size or ""
    if qty > 1:
        return f"{size} × {qty}" if size else f"× {qty}"
    return size


def _order_date(order: Order) -> str:
    """Дата заказа по-московски: в БД она в UTC, и ночная покупка иначе
    уезжала бы во вчерашний день — та же оговорка, что в отчётах (stats_service)."""
    if order.created_at is None:
        return ""
    return order.created_at.astimezone(ZoneInfo(REPORT_TZ)).strftime("%Y-%m-%d")


def build_pages(
    orders: list[Order],
    delivery_labels: dict[str, str],
    products: dict[int, Product],
) -> dict[str, list[dict]]:
    """Раскладывает заказы по листам: {название листа: [строки]}.

    Строка — это один размер одного товара из одного заказа. Раньше позиции
    товара сводились в одну строку («M, L»), но лист читают по размерам —
    в таком виде по нему не посчитать, сколько шить каждого. Поэтому размеры
    разъехались по своим строкам; количество одного размера по-прежнему
    в ячейке размера («M × 2»), отдельного столбца под него нет.

    Группируем по товару, а не по одному названию: две футболки разного цвета
    названы одинаково, и сливать их нельзя — шьются они порознь.

    «Цвет» и «Вес» берём из карточки товара; название — из позиции заказа, потому
    что там оно снято на момент покупки и не меняется задним числом. «Заплачено» —
    сумма по этой строке, «Стоимость доставки» и «Итог» — общие по заказу, они
    повторяются во всех его строках. Status не заполняем вовсе: начальное
    «Не пошито» проставит новой строке сам GoogleSheet.

    Заказ, в котором больше одного товара, дополнительно попадает целиком
    на сводный лист «Мультизаказ» — см. MULTI_ORDER_TITLE.

    Заказ, который покупатель уже получил, идёт не на листы товаров и не на
    «Мультизаказ», а только в архив «Выполненные» — см. DONE_TITLE. Каждая его
    позиция — одной строкой, как на листе товара.
    """
    pages: dict[str, list[dict]] = defaultdict(list)
    for order in orders:
        done = order.status in DONE_STATUSES
        # Ключ — товар и размер. Товар, а не одно название: у разных товаров имя
        # может совпасть. product_id пуст у позиций, чей товар успели удалить, —
        # такие сводим по имени, цвет и вес для них взять всё равно неоткуда.
        # Две позиции с одним размером (админ дозаказал) складываются по количеству.
        by_line: dict[tuple, list] = defaultdict(list)
        for item in order.items:
            by_line[(item.product_id, item.name, item.size or "")].append(item)

        # заказ из нескольких разных ТОВАРОВ (а не размеров) — сборный
        distinct_products = {(product_id, name) for product_id, name, _ in by_line}
        multi = len(distinct_products) >= MULTI_ORDER_MIN

        for (product_id, name, size), items in by_line.items():
            product = products.get(product_id)
            qty = sum(i.qty for i in items)
            # Поля — в том же порядке, что столбцы на листе (GoogleSheet.HEADERS),
            # хотя на раскладку порядок ключей не влияет: столбец ищется по имени
            row = {
                "Order ID": order.number,
                "Трек отправки": order.tracking_number or "",
                "ФИО": order.full_name or "",
                "Адрес доставки": _address(order),
                "Телефон": order.phone or "",
                "Почта": order.email,
                "Товар": name,
                "Цвет": (product.color or "") if product else "",
                "Размер": _size_cell(size, qty),
                "Вес": (product.weight or "") if product else "",
                "Заплачено": sum(i.price * i.qty for i in items),
                "Стоимость доставки": order.delivery_price,
                "Итог": order.total,
                "Дата заказа": _order_date(order),
                "Способ доставки": delivery_labels.get(order.delivery_method, order.delivery_method),
            }
            if done:
                pages[DONE_TITLE].append(row)
                continue
            # На лист товара идёт только его позиция — иначе по листу «Футболка»
            # нельзя было бы посчитать, сколько футболок шить.
            pages[sheet_title(name)].append(row)
            if multi:
                # тот же самый dict, а не копия: строку из него никто не меняет
                pages[MULTI_ORDER_TITLE].append(row)

    for title, rows in pages.items():
        if title in (MULTI_ORDER_TITLE, DONE_TITLE):
            # сводный лист и архив читают по заказам — держим позиции одного рядом
            rows.sort(key=lambda r: (r["Дата заказа"], r["Order ID"], r["Товар"], r["Цвет"]))
        else:
            # лист товара читают по размерам: сначала все S, потом все M...
            rows.sort(key=lambda r: (size_sort_key(r["Размер"]), r["Цвет"], r["Дата заказа"]))
    return pages


async def collect_pages(db: AsyncSession) -> dict[str, list[dict]]:
    """Готовит строки для выгрузки. В Google при этом не ходим — только читаем базу."""
    methods = await db.execute(select(DeliveryMethod))
    delivery_labels = {m.code: m.label for m in methods.scalars()}

    # Цвет и вес живут в карточке товара, а не в позиции заказа: их завели ради
    # отшива уже после того, как часть заказов была оформлена, и снимка на момент
    # покупки у старых позиций просто нет. Значит, берём текущее значение.
    catalog = await db.execute(select(Product))
    products = {p.id: p for p in catalog.scalars()}

    result = await db.execute(
        select(Order)
        .where(Order.status.in_(EXPORTED_STATUSES))
        .options(selectinload(Order.items))
        .order_by(Order.created_at)  # в таблице строки лягут в порядке продаж
    )
    return build_pages(list(result.scalars()), delivery_labels, products)


def _push_sync(pages: dict[str, list[dict]]) -> tuple[int, int, int, int]:
    """Синхронная часть: gspread блокирует поток, поэтому её зовут в to_thread.

    Возвращает (сколько листов прошли, добавлено строк, обновлено строк,
    перенесено строк в «Выполненные»).
    """
    sheet = GoogleSheet(
        settings.google_sheets_key_file,
        settings.google_sheets_id,
        timeout=settings.sheets_request_timeout_seconds,
    )

    # Порядок столбцов задаёт код, а листы из прошлых выгрузок размечены так, как
    # было тогда. Если порядок поменяли, сначала перекладываем столбцы на всех
    # листах разом — до первой записи, иначе строки сверялись бы не с теми ячейками.
    # Когда всё уже на месте, это два чтения и ни одной записи.
    plan = sheet.plan_columns()
    if plan.moves:
        sheet.apply_columns(plan)
        print(f"[sheets] столбцы переставлены под новый порядок на листах: {', '.join(plan.moves)}")

    # Полученные заказы переезжают в архив. Искать их строки — на листах их
    # товаров и на «Мультизаказе» (оттуда — если на листе товара строки не нашлось).
    done_rows = pages.get(DONE_TITLE, [])
    sources = [t for t in sorted({sheet_title(r["Товар"]) for r in done_rows}) if sheet.exists(t)]
    if done_rows and sheet.exists(MULTI_ORDER_TITLE):
        sources.append(MULTI_ORDER_TITLE)

    # Архив — первым: строка сначала появляется там и только потом исчезает с листа
    # товара. Сорвётся запись на середине — строка окажется в двух местах (следующая
    # выгрузка уберёт лишнюю), но не пропадёт. Листы, откуда что-то уехало, проходим,
    # даже если своих заказов у них не осталось, — чтобы убрать переехавшее.
    titles = ([DONE_TITLE] if done_rows else []) + sorted((set(pages) - {DONE_TITLE}) | set(sources))

    added = updated = moved = 0
    for i, title in enumerate(titles):
        if title == DONE_TITLE:
            result = sheet.sync_orders(
                title, done_rows, None,
                carry_from=sources, archive=True, new_status=DONE_NEW_STATUS,
            )
        else:
            # чем отделять группы пустой строкой: на листе товара это размер,
            # на сводном — заказ (его позиции должны стоять вместе).
            # Из архива строка может вернуться, если заказу сняли «получен»
            # (стёрли трек), — тогда со своими отметками, а не «Не пошито».
            group_header = "Order ID" if title == MULTI_ORDER_TITLE else "Размер"
            result = sheet.sync_orders(title, pages.get(title, []), group_header, carry_from=[DONE_TITLE])
            if result[2]:
                print(f"[sheets] «{title}»: вернулось из «{DONE_TITLE}» строк: {result[2]}")
        added += result[0]
        updated += result[1]
        if title == DONE_TITLE:
            moved = result[2]
        # пауза между листами: Sheets API считает запросы, а не строки
        if i + 1 < len(titles):
            time.sleep(settings.sheets_request_delay_seconds)
    return len(titles), added, updated, moved


async def export_all() -> tuple[int, int, int, int]:
    """Полная синхронизация. Возвращает (листов, добавлено, обновлено, в архив)."""
    problem = configuration_problem()
    if problem is not None:
        raise SheetsNotConfigured(problem)

    async with AsyncSessionLocal() as db:
        pages = await collect_pages(db)

    if not pages:
        return 0, 0, 0, 0

    # Потолок на весь поход в Google. Сам поток отменить нельзя — asyncio.to_thread
    # этого не умеет, — но управление вернётся, задача закроется с ошибкой,
    # и воркер продолжит разбирать очередь вместо того чтобы стоять навсегда.
    # Поток при этом не бессмертен: его добьёт таймаут запроса (см. GoogleSheet).
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_push_sync, pages),
            timeout=settings.sheets_job_timeout_minutes * 60,
        )
    except TimeoutError:
        raise SheetsExportTimeout(
            f"Google не ответил за {settings.sheets_job_timeout_minutes} мин — выгрузка прервана"
        ) from None


async def _claim_job(db: AsyncSession) -> ExportJob | None:
    """Берёт из очереди самую старую невыполненную задачу и помечает её начатой."""
    result = await db.execute(
        select(ExportJob).where(ExportJob.status == "pending").order_by(ExportJob.id).limit(1)
    )
    job = result.scalar_one_or_none()
    if job is None:
        return None
    job.status = "running"
    job.started_at = datetime.now(timezone.utc)
    await db.commit()
    return job


async def run_pending_job() -> bool:
    """Разбирает одну задачу из очереди. False — очередь пуста."""
    async with AsyncSessionLocal() as db:
        job = await _claim_job(db)
        if job is None:
            return False

        print(f"[sheets] задача #{job.id}: начали выгрузку")
        started = time.monotonic()
        try:
            pages, added, updated, moved = await export_all()
        except asyncio.CancelledError:
            # Остановка контейнера на середине: возвращаем задачу в очередь,
            # чтобы после перезапуска её доделали, а не потеряли
            job.status = "pending"
            job.started_at = None
            await db.commit()
            raise
        except Exception as e:  # noqa: BLE001 — в задачу пишем любую причину, цикл живёт дальше
            job.status = "error"
            job.message = f"{type(e).__name__}: {e}"[:MESSAGE_LIMIT]
            print(f"[sheets] задача #{job.id}: ошибка за {time.monotonic() - started:.0f} с — {job.message}")
        else:
            job.status = "done"
            job.rows_added = added
            job.message = f"листов {pages}, новых заказов {added}, обновлено {updated}"
            if moved:
                job.message += f", в «{DONE_TITLE}» перенесено {moved}"
            # время в лог: по нему видно, когда выгрузка начнёт подбираться к потолку
            print(f"[sheets] задача #{job.id}: {job.message} (за {time.monotonic() - started:.0f} с)")

        job.finished_at = datetime.now(timezone.utc)
        await db.commit()
        return True


async def reset_stale_jobs() -> None:
    """Задачи, застрявшие в running после падения воркера, закрываем с ошибкой.

    Иначе админка вечно показывала бы «идёт выгрузка»: тот, кто её выполнял,
    уже не существует, а сама по себе строка не изменится.
    """
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            update(ExportJob)
            .where(ExportJob.status == "running")
            .values(
                status="error",
                message="Выгрузка прервана перезапуском — запустите ещё раз",
                finished_at=datetime.now(timezone.utc),
            )
        )
        await db.commit()
        if result.rowcount:
            print(f"[sheets] закрыто незавершённых задач: {result.rowcount}")


async def poll_forever() -> None:
    """Цикл разбора очереди: живёт, пока живёт контейнер."""
    print(
        f"[sheets] жду задачи на выгрузку, проверка раз в "
        f"{settings.sheets_poll_interval_seconds} с"
    )
    while True:
        try:
            # пока задачи есть — разбираем подряд, не досыпая между ними
            while await run_pending_job():
                pass
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — разовый сбой базы не должен ронять цикл
            print(f"[sheets] сбой очереди: {e}")
        await asyncio.sleep(settings.sheets_poll_interval_seconds)
