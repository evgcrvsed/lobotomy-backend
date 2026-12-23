"""Синхронизация проданных позиций с Google-таблицей.

Лист — товар, строка — заказ, в котором этот товар купили. Нужно это не для
отчётности, а для работы: по листу владелец заказывает отшив и прямо в нём
ведёт отметку «Не пошито / Пошито».

Отсюда главное правило: выгрузка не переписывает лист вслепую, а сверяется
с ним. Отметка о пошиве (Status), комментарий владельца к заказу (столбец
«Комментарий») и цвета, которыми владелец красит заказы, переезжают к своей
строке по ключу и никогда не затираются; строки, которых в выгрузке уже нет,
не удаляются, а сдвигаются вниз. Треки, которые владелец вписал в таблицу,
синхронизация сначала забирает в заказы на сайте (sheets_tracks.py). Отметок
«выгружено» в базе нет: что уже в таблице, знает сама таблица.

С листа товара уходят только две вещи — обе вместе с отметками, комментариями
и цветами: заказ, который покупатель получил (на лист «Выполненные», DONE_TITLE),
и строка, которую владелец отметил «манибэк» (на лист «Манибэк», REFUND_TITLE).
Сначала строки появляются там и только потом исчезают с листа товара. Копия
строки на «Мультизаказе» при этом тоже исчезает, а её комментарий дописывается
к строке в архиве.

В конце прохода пересобирается сводка Stats (STATS_TITLE): по строке на позицию —
сколько штук в каком статусе и на какую сумму надо заказать и уже заказано.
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
from backend.services.sheets_service import (
    HEADER_FORMAT,
    GoogleSheet,
    sheet_title,
    size_group,
    size_sort_key,
)
from backend.services.sheets_tracks import TrackImport, import_tracks, remember_tracks
from backend.services.stats_service import REPORT_TZ
from backend.services.track_notices import send_due_notices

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

# Возвраты. Строка, у которой владелец поставил Status «манибэк», уезжает на свой
# лист — с листа товара, «Мультизаказа» или из «Выполненных», вместе с отметкой
# и цветами: шить её не нужно, и в Stats ей не место. Решает отметка, а не база —
# в базе возврат никак не помечен. Лист — архив: попавшее туда само не уходит,
# даже если поменять там Status (вернуть строку можно только руками), и туда
# не дотягивается «Выполненные», если заказ потом всё-таки вручили.
REFUND_TITLE = "Манибэк"
REFUND_STATUS = "Манибэк"

# Сводка по позициям: сколько штук в каком статусе и на какую сумму. Позиция —
# это лист товара; считаются только заказы в работе (полученные уже в архиве,
# отменённые в выгрузку не попадают). Лист целиком пересобирается при каждой
# выгрузке — руками на нём ничего не ведут, и правки там не сохранятся.
STATS_TITLE = "Stats"
# Статусы, которые считаем по отдельности, — как их пишет владелец. Регистр
# не важен, одна опечатка прощается («закзано» — это «заказано»); всё прочее
# (пусто, что-то своё) — в «Другие». Возвратов здесь нет: строки с «манибэк»
# уезжают на свой лист. «Не пошито» — это и есть «надо заказать»: с ним
# выгрузка ставит новую строку, а заказав отшив, владелец меняет его на «Заказано».
STATS_KINDS = ("Не пошито", "Заказано", "Пошито", "Отправлено")
STATS_OTHER = "Другие"
STATS_HEADERS = [
    "Позиция", "Себес, ₽",
    "Не пошито, шт", "Заказано, шт", "Пошито, шт", "Отправлено, шт", "Другие, шт",
    "Надо заказать, ₽", "Заказано, ₽",
    "Надо заказать по размерам",
]
MONEY_FORMAT = {"numberFormat": {"type": "NUMBER", "pattern": "#,##0"}}

# Суммы сводки — по себестоимости вещи (Product.cost_price): сколько стоит заказать
# отшив, а не сколько заплатили покупатели. Где себестоимость не вписана, берём то,
# что заплатил покупатель («Заплачено»). Цена штуки, по которой посчитано, стоит
# в «Себес» рядом с названием позиции.
# Себестоимость едет от базы до сводки в строке выгрузки под этим служебным полем
# и на листы товаров не пишется: по ней видна наценка (см. Product.cost_price).
COST_FIELD = "_себестоимость_шт"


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
                # не столбец листа: для сводки Stats, выгрузка снимает его до записи
                COST_FIELD: product.cost_price if product else None,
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


def _normalize(text) -> str:
    return " ".join(str(text or "").lower().replace("ё", "е").split())


def _one_edit_apart(a: str, b: str) -> bool:
    """Строки равны или отличаются одной буквой: пропущенной, лишней или другой."""
    if abs(len(a) - len(b)) > 1:
        return False
    i = j = edits = 0
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            i += 1
            j += 1
            continue
        edits += 1
        if edits > 1:
            return False
        if len(a) > len(b):
            i += 1
        elif len(a) < len(b):
            j += 1
        else:
            i += 1
            j += 1
    return edits + (len(a) - i) + (len(b) - j) <= 1


_KINDS_NORMALIZED = {_normalize(kind): kind for kind in STATS_KINDS}


def status_kind(status) -> str:
    """К какому столбцу сводки относится Status строки (STATS_KINDS или STATS_OTHER)."""
    text = _normalize(status)
    if not text:
        return STATS_OTHER
    for norm, kind in _KINDS_NORMALIZED.items():
        if _one_edit_apart(text, norm):
            return kind
    return STATS_OTHER


def is_refund(status) -> bool:
    """Отметка о возврате: «манибэк», без учёта регистра и с одной опечаткой («манибек»)."""
    text = _normalize(status)
    return bool(text) and _one_edit_apart(text, _normalize(REFUND_STATUS))


def _route_refunds(
    sheet: GoogleSheet,
    pages: dict[str, list[dict]],
    ours: list[str],
) -> tuple[list[dict], list[str], dict[str, set[tuple[str, ...]]]]:
    """Какие строки едут в «Манибэк»; снимает их со всех прочих страниц выгрузки.

    ours — листы с нашими столбцами (их и смотрим). Возвращает (строки для
    «Манибэка», листы, откуда их забирать, {лист: ключи отмеченных на нём строк} —
    забирать можно только их: не соседнюю позицию того же заказа и не копию
    строки с другого листа, где отметки нет).

    Отметки ищем сначала на листах товаров — там основная строка, — потом в
    «Выполненных» и на «Мультизаказе». Что уже лежит в «Манибэке», там и остаётся.
    Строку из базы сводим с отмеченной той же лесенкой ключей, что и при
    перекладке листа (правка размера в заказе не уведёт строку обратно в шитьё).
    Отмеченная строка, которой в выгрузке нет (заказ отменили или удалили),
    переезжает как лежит.
    """
    status_col = GoogleSheet.HEADERS.index("Status")
    pool: dict[tuple[str, ...], tuple] = {}
    if REFUND_TITLE in ours:
        pool.update(sheet.index(REFUND_TITLE))
    order = [t for t in ours if t not in (REFUND_TITLE, DONE_TITLE, MULTI_ORDER_TITLE)]
    order += [t for t in (DONE_TITLE, MULTI_ORDER_TITLE) if t in ours]
    sources = []
    allowed: dict[str, set[tuple[str, ...]]] = {}
    for title in order:
        marked = {
            key: found for key, found in sheet.index(title).items()
            if key not in pool and is_refund(found[1][status_col])
        }
        if marked:
            sources.append(title)
            allowed[title] = set(marked)
            pool.update(marked)
    if not pool:
        return [], [], {}

    unique: dict[tuple[str, ...], dict] = {}
    for rows in pages.values():
        for row in rows:
            unique.setdefault(sheet.key_of(row), row)
    from_db = list(unique.values())
    matched = sheet.match(from_db, pool)
    refund_rows = [from_db[i] for i in matched]
    routed = {sheet.key_of(row) for row in refund_rows}
    for title in pages:
        pages[title] = [row for row in pages[title] if sheet.key_of(row) not in routed]

    for key in pool.keys() - set(matched.values()):
        data = dict(zip(GoogleSheet.HEADERS, pool[key][1]))
        data.pop("Status")
        if str(data["Order ID"]).strip() and str(data["Товар"]).strip():
            refund_rows.append(data)
    refund_rows.sort(key=lambda r: (str(r["Дата заказа"]), str(r["Order ID"]), str(r["Товар"]), str(r["Цвет"])))
    return refund_rows, sources, allowed


def _pieces(size_cell) -> int:
    """Сколько штук в строке: количество живёт в ячейке размера («M × 2»)."""
    text = str(size_cell or "")
    if "×" not in text:
        return 1
    tail = text.split("×", 1)[1].strip()
    return int(tail) if tail.isdigit() else 1


def _rubles(value) -> int:
    """«Заплачено» из строки. Из базы приходит число; на всякий случай — и текст."""
    if isinstance(value, (int, float)):
        return int(value)
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    return int(digits) if digits else 0


def _sizes_text(to_order: dict[tuple[str, str], int]) -> str:
    """«S — 2, M — 1»; если у позиции несколько цветов — по цветам через «;»."""
    def sizes(color: str) -> str:
        items = sorted(
            ((size, n) for (c, size), n in to_order.items() if c == color),
            key=lambda item: size_sort_key(item[0]),
        )
        return ", ".join(f"{size or 'без размера'} — {n}" for size, n in items)

    colors = sorted({color for color, _ in to_order}, key=str.casefold)
    if len(colors) <= 1:
        return sizes(colors[0]) if colors else ""
    return "; ".join(f"{color or 'без цвета'}: {sizes(color)}" for color in colors)


def _unit_price_cell(prices: set[int]):
    """«Себес»: цена штуки, по которой посчитаны суммы позиции.

    Одна цена — число. Несколько разных (под одним названием два товара с разной
    себестоимостью, или себестоимости нет, а покупатели платили по-разному) —
    все по возрастанию через « / ».
    """
    if not prices:
        return ""
    if len(prices) == 1:
        return next(iter(prices))
    return " / ".join(f"{price:,}".replace(",", " ") for price in sorted(prices))


def build_stats(
    rows_by_title: dict[str, list[dict]],
    updated_at: datetime,
) -> tuple[list[list], list[list[dict | None]]]:
    """Таблица сводки и её оформление: строка на позицию, внизу — итого.

    Штуки считаются по ячейке размера («M × 2» — две). Суммы — по себестоимости:
    себестоимость штуки (COST_FIELD строки) × штуки; где её нет — «Заплачено»
    этой строки. В «Себес» — цена штуки, по которой это посчитано: себестоимость
    или, без неё, сколько покупатель заплатил за штуку. Позиции без заказов
    в работе в сводку не попадают.
    """
    table: list[list] = [list(STATS_HEADERS)]
    totals = [0] * 7  # пять столбцов штук и два — рублей
    for title in sorted(rows_by_title, key=str.casefold):
        rows = rows_by_title[title]
        if not rows:
            continue
        pieces = dict.fromkeys((*STATS_KINDS, STATS_OTHER), 0)
        rubles = dict.fromkeys(("Не пошито", "Заказано"), 0)
        to_order: dict[tuple[str, str], int] = defaultdict(int)
        unit_prices: set[int] = set()
        for row in rows:
            kind = status_kind(row.get("Status"))
            count = _pieces(row.get("Размер"))
            pieces[kind] += count
            unit_cost = row.get(COST_FIELD)
            paid = _rubles(row.get("Заплачено"))
            unit_prices.add(unit_cost if unit_cost is not None else (round(paid / count) if count else paid))
            if kind in rubles:
                rubles[kind] += paid if unit_cost is None else unit_cost * count
            if kind == "Не пошито":
                color = str(row.get("Цвет") or "").strip()
                to_order[(color, size_group(row.get("Размер")))] += count
        numbers = [*(pieces[k] for k in (*STATS_KINDS, STATS_OTHER)), rubles["Не пошито"], rubles["Заказано"]]
        totals = [t + n for t, n in zip(totals, numbers)]
        table.append([title, _unit_price_cell(unit_prices), *numbers, _sizes_text(to_order)])
    total_line = len(table)
    table.append(["Итого", "", *totals, ""])
    table.append([])
    table.append([f"Обновлено {updated_at:%d.%m.%Y %H:%M} (МСК)"])

    bold = {"textFormat": {"bold": True}}
    price_col = STATS_HEADERS.index("Себес, ₽")
    money_cols = (price_col, STATS_HEADERS.index("Надо заказать, ₽"), STATS_HEADERS.index("Заказано, ₽"))
    # «Себес» с несколькими ценами — текст; прижимаем вправо, как и числа рядом
    price_format = {**MONEY_FORMAT, "horizontalAlignment": "RIGHT"}

    def cell_format(c: int) -> dict | None:
        if c == price_col:
            return price_format
        return MONEY_FORMAT if c in money_cols else None

    formats: list[list[dict | None]] = [[HEADER_FORMAT] * len(STATS_HEADERS)]
    for line in table[1:total_line]:
        formats.append([cell_format(c) for c in range(len(line))])
    formats.append([{**bold, **(cell_format(c) or {})} for c in range(len(table[total_line]))])
    return table, formats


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


def _take_costs(sheet: GoogleSheet, pages: dict[str, list[dict]]) -> dict[tuple[str, ...], int | None]:
    """Снимает со строк выгрузки себестоимость штуки: {ключ строки: себестоимость}.

    Одна и та же строка может лежать на двух страницах (лист товара и
    «Мультизаказ» держат один и тот же dict) — со второй снимать уже нечего.
    """
    costs: dict[tuple[str, ...], int | None] = {}
    for rows in pages.values():
        for row in rows:
            if COST_FIELD in row:
                costs[sheet.key_of(row)] = row.pop(COST_FIELD)
    return costs


def open_sheet() -> GoogleSheet:
    return GoogleSheet(
        settings.google_sheets_key_file,
        settings.google_sheets_id,
        timeout=settings.sheets_request_timeout_seconds,
    )


def _read_sync() -> tuple[GoogleSheet, list[str]]:
    """Первая половина похода в Google: привести столбцы к порядку и прочитать листы.

    Возвращает (таблица с прочитанными листами, названия листов с нашими столбцами).
    Синхронная, как и _push_sync: gspread блокирует поток, поэтому их зовут в to_thread.
    """
    sheet = open_sheet()

    # Столбцы задаёт код, а листы из прошлых выгрузок размечены так, как было
    # тогда. Если столбец добавили или порядок поменяли, сначала приводим к новому
    # все листы разом — до первой записи, иначе строки сверялись бы не с теми
    # ячейками. Там же шапки берутся под защиту. Когда всё уже на месте, это
    # три чтения и ни одной записи.
    plan = sheet.plan_columns()
    if plan.fixes or plan.protect:
        sheet.apply_columns(plan)
        for title, headers in plan.added.items():
            print(f"[sheets] «{title}»: дописаны столбцы {', '.join(headers)}")
        moved_columns = [t for t in plan.fixes if any("moveDimension" in r for r in plan.fixes[t])]
        if moved_columns:
            print(f"[sheets] столбцы переставлены под новый порядок на листах: {', '.join(moved_columns)}")

    # Все наши листы читаем сразу, до архивов: архив собирает к себе комментарии
    # со всех копий своих строк (GoogleSheet._notes_elsewhere). Лишних запросов
    # в этом нет — слепок листа потом достаётся его же перекладке.
    ours = [*plan.in_order, *plan.fixes]  # листы с нашими столбцами
    for title in ours:
        sheet.index(title)
    return sheet, ours


def _push_sync(
    sheet: GoogleSheet,
    ours: list[str],
    pages: dict[str, list[dict]],
) -> tuple[int, int, int, int, int]:
    """Вторая половина: перекладывает листы, прочитанные в _read_sync, и пишет сводку.

    Возвращает (сколько листов прошли, добавлено строк, обновлено строк,
    перенесено строк в «Выполненные», перенесено строк в «Манибэк»).
    """
    # Себестоимость — не столбец листа: снимаем её со строк до всякой сверки
    # и записи (GoogleSheet отверг бы незнакомое поле), а сводке отдаём по ключу строки
    costs = _take_costs(sheet, pages)

    # Возвраты: отмеченные «манибэк» строки едут в свой архив, с прочих страниц
    # выгрузки они сняты (в том числе из «Выполненных» — возврат важнее вручения).
    refund_rows, refund_sources, refund_keys = _route_refunds(sheet, pages, ours)

    # Полученные заказы переезжают в архив. Искать их строки — на листах их
    # товаров и на «Мультизаказе» (оттуда — если на листе товара строки не нашлось).
    done_rows = pages.get(DONE_TITLE, [])
    sources = [t for t in sorted({sheet_title(r["Товар"]) for r in done_rows}) if sheet.exists(t)]
    if done_rows and sheet.exists(MULTI_ORDER_TITLE):
        sources.append(MULTI_ORDER_TITLE)

    # Архивы — первыми: строка сначала появляется там и только потом исчезает с листа
    # товара. Сорвётся запись на середине — строка окажется в двух местах (следующая
    # выгрузка уберёт лишнюю), но не пропадёт. «Манибэк» — раньше «Выполненных»:
    # из них он тоже может забрать строку. Листы, откуда что-то уехало, проходим,
    # даже если своих заказов у них не осталось, — чтобы убрать переехавшее.
    archives = [REFUND_TITLE] if refund_rows else []
    if done_rows or DONE_TITLE in refund_sources:
        archives.append(DONE_TITLE)
    rest = (set(pages) | set(sources) | set(refund_sources)) - {DONE_TITLE, REFUND_TITLE}
    titles = archives + sorted(rest)

    added = updated = moved = refunded = 0
    for i, title in enumerate(titles):
        if title == REFUND_TITLE:
            result = sheet.sync_orders(
                title, refund_rows, None,
                carry_from=refund_sources, carry_keys=refund_keys, archive=True, new_status=REFUND_STATUS,
            )
            refunded = result[2]
        elif title == DONE_TITLE:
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
        time.sleep(settings.sheets_request_delay_seconds)

    # Сводка — последней: она считает то, что только что легло на листы товаров,
    # вместе с отметками владельца. Сводный лист и архивы — не позиции.
    rows_by_title = {}
    for title in titles:
        if title in (DONE_TITLE, REFUND_TITLE, MULTI_ORDER_TITLE):
            continue
        rows = [dict(zip(GoogleSheet.HEADERS, row)) for row in sheet.synced.get(title, [])]
        for row in rows:
            row[COST_FIELD] = costs.get(sheet.key_of(row))
        rows_by_title[title] = rows
    table, formats = build_stats(rows_by_title, datetime.now(ZoneInfo(REPORT_TZ)))
    sheet.write_table(STATS_TITLE, table, formats)
    return len(titles), added, updated, moved, refunded


async def _sync_both_ways() -> tuple[tuple[int, int, int, int, int], TrackImport]:
    """Треки из таблицы — в заказы, потом заказы — в таблицу.

    Порядок важен: строки для листов собираются уже после того, как треки легли
    в базу, — иначе перекладка записала бы на их место пустоту. Не удалось
    забрать треки — до записи в таблицу дело не доходит вовсе.
    """
    sheet, ours = await asyncio.to_thread(_read_sync)
    async with AsyncSessionLocal() as db:
        tracks = await import_tracks(db, sheet.tracks(), EXPORTED_STATUSES)
        pages = await collect_pages(db)
    for line in tracks.lines():
        print(f"[sheets] трек заказа {line}")
    sheet.keep_tracks = set(tracks.unclear)

    if not pages:
        return (0, 0, 0, 0, 0), tracks

    # Снимаем до записи: _push_sync разбирает pages по ходу дела, а отметить надо
    # именно то, что уходит в таблицу, — на сайте трек за это время могут сменить
    written = {
        row["Order ID"]: row["Трек отправки"]
        for rows in pages.values() for row in rows
        if row["Order ID"] not in sheet.keep_tracks
    }
    counts = await asyncio.to_thread(_push_sync, sheet, ours, pages)
    async with AsyncSessionLocal() as db:
        await remember_tracks(db, written)
    return counts, tracks


async def export_all() -> tuple[tuple[int, int, int, int, int], TrackImport]:
    """Полная синхронизация.

    Возвращает ((листов, добавлено, обновлено, в «Выполненные», в «Манибэк»), что с треками).
    """
    problem = configuration_problem()
    if problem is not None:
        raise SheetsNotConfigured(problem)

    # Потолок на весь поход в Google. Сам поток отменить нельзя — asyncio.to_thread
    # этого не умеет, — но управление вернётся, задача закроется с ошибкой,
    # и воркер продолжит разбирать очередь вместо того чтобы стоять навсегда.
    # Поток при этом не бессмертен: его добьёт таймаут запроса (см. GoogleSheet).
    try:
        return await asyncio.wait_for(
            _sync_both_ways(),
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
            (pages, added, updated, moved, refunded), tracks = await export_all()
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
            if refunded:
                job.message += f", в «{REFUND_TITLE}» перенесено {refunded}"
            if tracks.summary():
                job.message += f", {tracks.summary()}"
            job.message = job.message[:MESSAGE_LIMIT]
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
            # письма — после выгрузки, а не внутри: кнопка в админке их не ждёт
            await send_due_notices()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — разовый сбой базы не должен ронять цикл
            print(f"[sheets] сбой очереди: {e}")
        await asyncio.sleep(settings.sheets_poll_interval_seconds)
