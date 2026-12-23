"""Клиент Google-таблицы: один лист на товар, одна строка на позицию заказа.

Низкий уровень — здесь только работа с самой таблицей, про заказы из БД
этот модуль не знает (этим занимается sheets_export.py). Разделение то же,
что у СДЭК: cdek_service.py — общение с чужим API, cdek_sync.py — наша логика.

Лист не дописывается, а перекладывается заново: строки идут в том порядке,
в каком их прислал sheets_export, а между группами (разными размерами) кладётся
пустая строка. Порядок строк на листе поэтому наш, а не «в каком пришли продажи».

Что при этом не теряется:
  * отметка о пошиве (Status) и комментарий владельца к заказу (Комментарий) —
    они переносятся к строке по её ключу (MANUAL_HEADERS);
  * трек, который владелец вписал в таблицу: до перекладки его забирают в базу
    (tracks → sheets_tracks.py), а непонятный остаётся в ячейке (keep_tracks);
  * заливка ячеек строки (владелец красит отправленные заказы) — она тоже едет
    вместе со строкой, а не остаётся на прежнем месте листа (ROW_FORMAT_FIELDS);
  * строки, которых в выгрузке больше нет (отменённый заказ, ручная запись), —
    они уезжают в конец листа, а не удаляются.

Отметок «выгружено» в базе для этого не нужно: что уже в таблице, знает сама
таблица — по ключу строки (KEY_HEADERS).

Порядок столбцов задаёт код (GoogleSheet.HEADERS), а читается лист по номеру
столбца. Поэтому, если порядок в коде поменяли или добавили столбец, листы из
прошлых выгрузок сначала приводятся к новому (plan_columns / apply_columns),
и только потом с ними сверяются строки. Заодно шапка каждого листа берётся под
защиту: по названиям столбцов выгрузка узнаёт лист (см. HEADER_PROTECTION).

gspread работает синхронно (внутри requests), поэтому вызывать его из async-кода
напрямую нельзя — см. asyncio.to_thread в sheets_export.py.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import gspread
from google.oauth2.service_account import Credentials
from gspread.exceptions import APIError, WorksheetNotFound
from gspread.utils import absolute_range_name, rowcol_to_a1

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

# Google не пускает эти символы в название листа и режет его на 100 знаках.
# Название товара приходит из админки, где ограничение другое (200) — приводим сами,
# иначе add_worksheet упадёт на первом же товаре со слэшем в названии.
FORBIDDEN_IN_TITLE = "[]:*?/\\"
MAX_TITLE = 100
FALLBACK_TITLE = "Без названия"

# Новый лист: 100 строк с запасом, дальше растим по мере надобности (_ensure_grid)
NEW_SHEET_ROWS = 100

# Первая строка на каждом листе — шапка
HEADER_ROWS = 1

# Шапки всех листов читаем одним запросом, но не безразмерным: диапазоны уходят
# в адрес GET-запроса, и на сотне листов он упёрся бы в предел длины URL
HEADER_READ_BATCH = 40

# Значения пишем как есть, без разбора «как при ручном вводе» (USER_ENTERED).
# С разбором телефон «+7 999 123-45-67» Google принимает за формулу и кладёт
# в ячейку #ERROR!, а имя или адрес, начинающийся с «=», стал бы живой формулой
# в чужой таблице. Числа при этом остаются числами: мы их числами и передаём.
# Тело листа пишется через updateCells, там то же правило держит _cell_data.
VALUE_INPUT = "RAW"

# Что из оформления ячеек едет вместе со строкой, когда выгрузка перекладывает
# лист: цвета — заливка и цвет текста — во всех столбцах строки. Владелец красит
# заказы (сейчас — зелёным «Трек отправки» у отправленных), и раньше при
# перекладке цвет оставался на месте, а заказы под ним менялись: добавился заказ —
# и зелёным оказывался соседний. Теперь цвета — часть строки, как Status.
# Шрифт, выравнивание, формат чисел сюда не входят: их ставят на весь столбец,
# и новые строки должны выглядеть как соседние, а не получать оформление по умолчанию.
# Пути — внутри CellData.userEnteredFormat, через точку.
ROW_FORMAT_FIELDS = (
    "backgroundColor",
    "backgroundColorStyle",
    "textFormat.foregroundColor",
    "textFormat.foregroundColorStyle",
)
# Маска записи тела листа: значение и цвета. Чего нет в маске (шрифт,
# выравнивание, примечания, проверки данных), запись не трогает вовсе.
BODY_FIELDS = ",".join(["userEnteredValue"] + [f"userEnteredFormat.{p}" for p in ROW_FORMAT_FIELDS])

# Строка листа, какой её прочитали: (номер строки, значения, цвета ячеек).
# Цвета — по ячейке на столбец, None там, где везти нечего.
SheetRow = tuple[int, list[str], list[dict | None]]

# Порядок размеров на листе. Магазин пользуется двумя шкалами — буквенной
# и Mini/Medium/Big; у одного товара в ходу одна из них, так что то, что
# в этом списке они идут подряд, ничему не мешает.
SIZE_ORDER = (
    "xxs", "xs", "s", "m", "l", "xl", "xxl", "xxxl",
    "mini", "medium", "big",
)
SIZE_RANK = {label: i for i, label in enumerate(SIZE_ORDER)}
# Незнакомый размер — после всех известных, дальше по алфавиту.
# Пустой размер (у товара их просто нет) — в самый конец.
RANK_UNKNOWN = len(SIZE_ORDER) + 1
RANK_EMPTY = len(SIZE_ORDER) + 2


def _apply_timeout(client, seconds: int) -> None:
    """Ограничивает время одного запроса к Google.

    Без этого gspread ждёт ответа бесконечно: requests без timeout висит на
    зависшем коннекте столько, сколько живёт сокет. Один такой запрос подвесил бы
    всю выгрузку — поток не вернулся бы, задача навсегда осталась «в работе».

    Способ ставить таймаут у gspread переезжал между версиями, поэтому пробуем
    и клиент, и его http_client, а если ни там ни там — правим саму сессию.
    """
    http_client = getattr(client, "http_client", None)
    for holder in (client, http_client):
        setter = getattr(holder, "set_timeout", None)
        if callable(setter):
            setter(seconds)
            return

    for holder in (client, http_client):
        session = getattr(holder, "session", None)
        if session is None:
            continue
        original = session.request

        def with_timeout(*args, _original=original, **kwargs):
            kwargs.setdefault("timeout", seconds)
            return _original(*args, **kwargs)

        session.request = with_timeout
        return

    print(f"[sheets] не удалось ограничить время запросов gspread {gspread.__version__}")


def rgb(r: int, g: int, b: int) -> dict:
    return {"red": r / 255, "green": g / 255, "blue": b / 255}


# Шапка любого листа выгрузки: персиковая заливка, жирный чёрный текст
HEADER_FORMAT = {
    "backgroundColor": rgb(255, 204, 153),
    "textFormat": {"bold": True, "foregroundColor": rgb(0, 0, 0)},
}
# Маска записи ячейки шапки: название и оформление из HEADER_FORMAT
HEADER_FIELDS = "userEnteredValue,userEnteredFormat.backgroundColor,userEnteredFormat.textFormat"

# Защита шапки от случайной правки. Названия столбцов — не подпись для глаз:
# по ним выгрузка узнаёт свои столбцы, и лист с переименованным столбцом она
# трогать откажется (_check_header). Так уже было: владелец случайно поправил
# название столбца, и выгрузка встала.
#
# Защита — с предупреждением (warningOnly): прежде чем дать изменить строку
# шапки, Google переспросит. Запрет с правом правки только у избранных здесь
# не помог бы: владелец таблицы правит защищённое всегда, и Google его даже
# не переспрашивает. Выгрузке защита не мешает: предупреждение показывается
# только в окне таблицы, а выгрузка пишет через API.
HEADER_PROTECTION = "Названия столбцов читает выгрузка с сайта — переименуете, и она остановится"


def sheet_title(name: str) -> str:
    """Название листа из названия товара — с оглядкой на запреты Google."""
    cleaned = "".join(" " if ch in FORBIDDEN_IN_TITLE else ch for ch in (name or ""))
    # лишние пробелы схлопываем: после замены запрещённых символов их станет много
    cleaned = " ".join(cleaned.split())[:MAX_TITLE]
    # апостроф по краям Google тоже не принимает
    return cleaned.strip("'").strip() or FALLBACK_TITLE


def _as_text(value) -> str:
    """Сравнивать значения приходится в том виде, в каком их отдаёт таблица:
    оттуда всё приходит строками, а у нас «Заплачено» — число."""
    return "" if value is None else str(value).strip()


def _row_format(cell: dict) -> dict | None:
    """Та часть оформления ячейки (из ответа includeGridData), что едет со строкой.

    Вложенность сохраняем как есть: {"textFormat": {"foregroundColor": …}} —
    в таком же виде updateCells принимает её обратно.
    """
    fmt = cell.get("userEnteredFormat") or {}
    carried: dict = {}
    for path in ROW_FORMAT_FIELDS:
        *parents, leaf = path.split(".")
        source = fmt
        for name in parents:
            source = source.get(name) or {}
        if leaf in source:
            target = carried
            for name in parents:
                target = target.setdefault(name, {})
            target[leaf] = source[leaf]
    return carried or None


def _cell_data(value, fmt: dict | None) -> dict:
    """Ячейка для updateCells.

    Значение — по тем же правилам, что VALUE_INPUT = RAW: строка остаётся строкой
    (телефон не станет формулой, «=…» в имени — тоже), число — числом. Пустое
    значение и пустое оформление просто не передаём: поля перечислены в маске
    запроса, и отсутствие значения там означает «очистить».
    """
    cell: dict = {}
    if isinstance(value, bool):
        cell["userEnteredValue"] = {"boolValue": value}
    elif isinstance(value, (int, float)):
        cell["userEnteredValue"] = {"numberValue": value}
    elif value is not None and str(value) != "":
        cell["userEnteredValue"] = {"stringValue": str(value)}
    if fmt:
        cell["userEnteredFormat"] = fmt
    return cell


def header_protection(sheet_id: int) -> dict:
    """Запрос, который защитит строку шапки листа (см. HEADER_PROTECTION).

    Строку целиком, без границ по столбцам: столбец, который допишут позже,
    окажется под защитой сам, без новой защиты.
    """
    return {"addProtectedRange": {"protectedRange": {
        "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": HEADER_ROWS},
        "description": HEADER_PROTECTION,
        "warningOnly": True,
    }}}


def _guards_header(protected: dict) -> bool:
    """Закрывает ли защищённый диапазон (из метаданных листа) всю строку шапки.

    Нулевые индексы Google в ответе опускает, отсюда умолчания. Подходит и
    защита, поставленная руками: две защиты на одной строке ни к чему.
    """
    span = protected.get("range") or {}
    return (
        span.get("startRowIndex", 0) == 0
        and span.get("endRowIndex", HEADER_ROWS) >= HEADER_ROWS
        and span.get("startColumnIndex", 0) == 0
        and "endColumnIndex" not in span
    )


def _merge_notes(notes) -> str:
    """Комментарии нескольких копий одной строки — в один, каждый с новой строки.

    Комментарий, все строки которого уже есть в собранном, не повторяем: так
    одинаковые копии и повторная выгрузка не размножают текст.
    """
    merged: list[str] = []
    for note in notes:
        text = _as_text(note)
        lines = {line.strip() for line in text.splitlines() if line.strip()}
        have = {line.strip() for block in merged for line in block.splitlines()}
        if lines and not lines <= have:
            merged.append(text)
    return "\n".join(merged)


def _is_grid(ws: gspread.Worksheet) -> bool:
    """Обычный лист с ячейками. Лист-диаграмму (OBJECT) читать как таблицу нельзя —
    Google отверг бы весь запрос шапок. Публичного свойства у gspread для этого нет."""
    return ws._properties.get("sheetType", "GRID") == "GRID"


def size_group(cell) -> str:
    """Размер без количества: «M × 3» → «M».

    Количество живёт в той же ячейке (отдельного столбца под него нет), но
    к группировке и к опознанию строки оно отношения не имеет: доложили ещё
    одну футболку того же размера — это та же строка, а не новая.
    """
    return _as_text(cell).split("×")[0].strip()


def size_sort_key(cell) -> tuple[int, str]:
    """По чему сортировать строки внутри листа."""
    label = size_group(cell)
    if not label:
        return (RANK_EMPTY, "")
    normalized = label.casefold()
    if normalized in SIZE_RANK:
        return (SIZE_RANK[normalized], "")
    return (RANK_UNKNOWN, normalized)


class SheetLayoutError(Exception):
    """Столбцы на листе не те, что ждёт выгрузка, — писать в такой лист нельзя."""


@dataclass
class ColumnsPlan:
    """Что сделать с листами, чтобы на всех столбцы шли как в HEADERS, а шапка была под защитой."""

    # листы, где столбцы уже как надо
    in_order: list[str] = field(default_factory=list)
    # лист -> запросы, которые приведут его столбцы к HEADERS:
    # допишут недостающие (ADDED_HEADERS) и переставят остальные
    fixes: dict[str, list[dict]] = field(default_factory=dict)
    # лист -> какие столбцы на нём допишутся (запросы для этого — в fixes)
    added: dict[str, list[str]] = field(default_factory=dict)
    # лист -> его id: шапку надо взять под защиту, её там ещё нет
    protect: dict[str, int] = field(default_factory=dict)
    # лист -> его шапка: пустой лист или не наш набор столбцов — такие не трогаем
    foreign: dict[str, list[str]] = field(default_factory=dict)


def column_moves(sheet_id: int, current: list[str], target: list[str]) -> list[dict]:
    """Запросы moveDimension, которые переставят столбцы из порядка current в target.

    Двигаем именно столбцы, а не переписываем значения: со столбцом переезжает
    всё, что в нём есть, — отметки владельца в Status, ширина, форматирование.
    Это то же самое, что перетащить столбец мышкой.

    Ставим столбцы на место по одному слева направо. На шаге i всё левее уже
    стоит как надо, поэтому нужный столбец всегда правее и едет только влево.
    Это не случайность: destinationIndex у moveDimension считается по сетке
    до того, как столбец вынули, и при сдвиге вправо столбец оказался бы на
    одну позицию левее указанной. При сдвиге влево такой поправки нет.
    """
    order = list(current)
    requests = []
    for i, header in enumerate(target):
        j = order.index(header)
        if j == i:
            continue
        requests.append({
            "moveDimension": {
                "source": {
                    "sheetId": sheet_id,
                    "dimension": "COLUMNS",
                    "startIndex": j,
                    "endIndex": j + 1,
                },
                "destinationIndex": i,
            }
        })
        order.insert(i, order.pop(j))
    return requests


class GoogleSheet:
    # Столбцы на листе идут ровно в этом порядке. Переставлять их здесь можно:
    # листы из прошлых выгрузок выгрузка сама переложит под новый порядок
    # (plan_columns / apply_columns) — вместе с данными и отметками владельца.
    # Новый столбец вписывается сюда и в ADDED_HEADERS — тогда на старые листы
    # выгрузка допишет его сама. Переименовать столбец так нельзя: лист
    # с незнакомой шапкой выгрузка трогать откажется (_check_header) — для
    # этого листы придётся поправить руками.
    HEADERS = [
        "Order ID", "Трек отправки", "Status",
        "ФИО", "Адрес доставки", "Телефон", "Почта",
        "Товар", "Цвет", "Размер", "Вес",
        "Заплачено", "Стоимость доставки", "Итог",
        "Дата заказа", "Способ доставки",
        "Комментарий",
    ]

    # Столбцы, которых может не быть на листах из прошлых выгрузок: их вписали
    # в HEADERS позже. Лист, где не хватает только их, — всё равно наш: выгрузка
    # допишет недостающие сама, пустыми (plan_columns). Без любого другого
    # столбца лист по-прежнему чужой.
    ADDED_HEADERS = ("Комментарий",)

    # Чем строка опознаётся при повторной выгрузке.
    #
    # Правило, оплаченное двумя багами: в опознании не должно участвовать ничего,
    # что правят задним числом. Цвет и вес меняют в карточке товара, размер —
    # прямо в заказе; пока они были частью ключа, любая такая правка означала
    # «это другая строка»: прежняя уезжала вниз листа, рядом появлялась новая.
    #
    # Поэтому ключ не один, а лесенка — от точного к самому грубому. Строку ищем
    # сначала точным, остаток — всё более широким; что нашлось, то и перезаписываем.
    # Последняя ступень (заказ + товар) и есть то, что нужно: «сверяйся по заказу,
    # остальное просто обнови».
    #
    # Точная ступень нужна ради одного случая: две футболки разного цвета — это
    # два товара с одинаковым названием, и если обе взяли в одном заказе, различить
    # их строки больше нечем. Она разбирается первой, поэтому широкие ступени
    # не могут увести чужую строку. См. _match.
    KEY_LEVELS = (
        ("Order ID", "Товар", "Цвет", "Размер"),  # ничего не трогали
        ("Order ID", "Товар", "Размер"),          # поменяли цвет или вес товара
        ("Order ID", "Товар"),                    # поменяли ещё и размер в заказе
    )
    ID_HEADER = "Order ID"
    TRACK_HEADER = "Трек отправки"
    KEY_HEADERS = KEY_LEVELS[0]
    # Из ключа обязательны только эти: цвет и размер часто пусты,
    # и пустые они — нормальная часть ключа, а не повод отказать
    REQUIRED_HEADERS = ("Order ID", "Товар")

    # Столбцы, которые ведёт человек, а не выгрузка: отметка о пошиве (ради неё
    # таблица и существует) и комментарий владельца к заказу. Выгрузка их не
    # перезаписывает никогда — иначе затирала бы работу владельца, — а носит
    # вместе со строкой, куда бы та ни переехала: при сортировке листа, в архивы
    # и обратно. Новой строке Status получает начальное значение, комментарий — пустой.
    NOTE_HEADER = "Комментарий"
    MANUAL_HEADERS = ("Status", NOTE_HEADER)
    NEW_ROW_STATUS = "Не пошито"

    def __init__(self, key_file: str | Path, spreadsheet_id: str, timeout: int | None = None) -> None:
        creds = Credentials.from_service_account_file(
            filename=str(key_file), scopes=SCOPES
        )
        client = gspread.authorize(creds)
        if timeout:
            _apply_timeout(client, timeout)
        self.sh = client.open_by_key(spreadsheet_id)
        self._ws_cache: dict[str, gspread.Worksheet] = {}
        # Содержимое листов: {лист: {ключ строки: (номер строки, значения, цвета)}}.
        # Читаем лист один раз за проход — не ради скорости, а ради лимитов
        # Sheets API: проверять каждый заказ отдельным запросом нельзя, на сотне
        # заказов это упёрлось бы в 429 («60 запросов в минуту»).
        self._index_cache: dict[str, dict[tuple[str, ...], SheetRow]] = {}
        # Сколько строк занимало тело листа до нашей записи: хвост от прошлого
        # прохода надо затереть, иначе после сортировки останутся объедки
        self._body_len: dict[str, int] = {}
        # Список листов таблицы уже запрошен (см. _list_sheets / exists)
        self._listed = False
        # Переезды строк между листами за этот проход (см. sync_orders):
        # лист -> ключи строк, которые с него забрал архив,
        self._moved_out: dict[str, set[tuple[str, ...]]] = defaultdict(set)
        # и ключи всех строк, что лежат теперь в архиве
        self._archived: set[tuple[str, ...]] = set()
        # Строки заказов, какими они легли на лист в этом проходе (без хвоста
        # из строк вне выгрузки), в порядке HEADERS. По ним считается сводка Stats.
        self.synced: dict[str, list[list]] = {}
        # Треки, какими они были на листах при чтении: {лист: [(номер заказа, трек)]}
        self._tracks: dict[str, list[tuple[str, str]]] = {}
        # Заказы, чей трек в таблице не перезаписываем: вписано что-то непонятное,
        # на сайт оно не попало, и стереть его — потерять работу владельца
        self.keep_tracks: set[str] = set()
        # Листы (id), где шапка уже под защитой, — чтобы не ставить вторую (plan_columns)
        self._guarded: set[int] = set()

    # ---------- листы ----------

    def _list_sheets(self) -> list[gspread.Worksheet]:
        """Все обычные листы таблицы одним запросом; заодно наполняет кэш ws()."""
        worksheets = [w for w in self.sh.worksheets() if _is_grid(w)]
        for w in worksheets:
            # список листов уже на руках — ws() не придётся спрашивать о каждом
            self._ws_cache.setdefault(w.title, w)
        self._listed = True
        return worksheets

    def exists(self, title: str) -> bool:
        """Есть ли такой лист. В отличие от ws(), не создаёт его."""
        if not self._listed:
            self._list_sheets()
        return title in self._ws_cache

    def ws(self, title: str) -> gspread.Worksheet:
        if title not in self._ws_cache:
            try:
                w = self.sh.worksheet(title)
            except WorksheetNotFound:
                w = self.sh.add_worksheet(title=title, rows=NEW_SHEET_ROWS, cols=len(self.HEADERS))
                self._init_page(w)
            self._ws_cache[title] = w
        return self._ws_cache[title]

    def _init_page(self, ws: gspread.Worksheet) -> None:
        """Оформляет пустой лист: шапка и закреплённая первая строка (одним
        batchUpdate — он атомарный), затем защита шапки."""
        if ws.row_values(1):
            return
        width = len(self.HEADERS)
        if ws.col_count < width:
            # пустой лист мог остаться от выгрузки, когда столбцов было меньше
            ws.add_cols(width - ws.col_count)
        self.sh.batch_update({"requests": [
            {"updateCells": {
                "range": {
                    "sheetId": ws.id,
                    "startRowIndex": 0,
                    "endRowIndex": HEADER_ROWS,
                    "startColumnIndex": 0,
                    "endColumnIndex": width,
                },
                "rows": [{"values": [_cell_data(h, HEADER_FORMAT) for h in self.HEADERS]}],
                "fields": HEADER_FIELDS,
            }},
            {"updateSheetProperties": {
                "properties": {"sheetId": ws.id, "gridProperties": {"frozenRowCount": HEADER_ROWS}},
                "fields": "gridProperties.frozenRowCount",
            }},
        ]})
        if ws.id not in self._guarded:
            self._protect({ws.title: ws.id})

    def _protect(self, sheets: dict[str, int]) -> None:
        """Берёт под защиту шапку листов {название: id} — одним запросом.

        Защита — подстраховка от случайной правки, а не условие работы выгрузки.
        Поэтому отказ Google здесь не роняет выгрузку: пишем в лог и идём дальше,
        а защитить попробуем снова при следующем проходе.
        """
        try:
            self.sh.batch_update({"requests": [header_protection(sheet_id) for sheet_id in sheets.values()]})
        except APIError as e:
            print(f"[sheets] шапку не удалось взять под защиту ({', '.join(sheets)}): {e}")
            return
        self._guarded |= set(sheets.values())
        print(f"[sheets] шапка взята под защиту: {', '.join(sheets)}")

    def _ensure_grid(self, ws: gspread.Worksheet, rows: int) -> None:
        """Дорастить лист, если строк на нём меньше, чем мы собираемся записать.

        Раньше об этом заботился append_rows — он расширял лист сам. Мы пишем
        диапазоном, а запись за пределы сетки Google просто отвергает.
        """
        if ws.row_count < rows:
            ws.add_rows(rows - ws.row_count)

    # ---------- сводка ----------

    def write_table(
        self,
        title: str,
        rows: list[list],
        formats: list[list[dict | None]] | None = None,
        *,
        index: int = 0,
    ) -> None:
        """Лист, который целиком ведёт выгрузка (сводка Stats): переписывается полностью.

        Ручной работы на таком листе нет — ни Status, ни цветов владельца, — так что
        сверять не с чем: прежнее содержимое и оформление стираются, пишется новое.
        Всё одним batchUpdate (он атомарный — недописанной сводки не бывает):
        очистить лист, записать таблицу, закрепить шапку, подогнать ширину столбцов.

        formats — оформление ячеек, построчно, как rows (None — по умолчанию).
        Листа нет — он создаётся на позиции index (0 — первой вкладкой).
        """
        width = max((len(r) for r in rows), default=1)
        if self.exists(title):
            ws = self.ws(title)
        else:
            ws = self.sh.add_worksheet(
                title=title, rows=max(len(rows) + 20, NEW_SHEET_ROWS), cols=width, index=index,
            )
            self._ws_cache[title] = ws
        self._ensure_grid(ws, len(rows))
        if ws.col_count < width:
            ws.add_cols(width - ws.col_count)

        formats = formats or []
        cells = []
        for r, row in enumerate(rows):
            row_formats = formats[r] if r < len(formats) else []
            cells.append({"values": [
                _cell_data(row[c] if c < len(row) else "", row_formats[c] if c < len(row_formats) else None)
                for c in range(width)
            ]})

        sheet_id = ws.id
        self.sh.batch_update({"requests": [
            # без индексов — весь лист: стираем значения и оформление прошлой сводки
            {"updateCells": {"range": {"sheetId": sheet_id}, "fields": "userEnteredValue,userEnteredFormat"}},
            {"updateCells": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": 0,
                    "endRowIndex": len(rows),
                    "startColumnIndex": 0,
                    "endColumnIndex": width,
                },
                "rows": cells,
                "fields": "userEnteredValue,userEnteredFormat",
            }},
            {"updateSheetProperties": {
                "properties": {"sheetId": sheet_id, "gridProperties": {"frozenRowCount": 1}},
                "fields": "gridProperties.frozenRowCount",
            }},
            {"autoResizeDimensions": {
                "dimensions": {"sheetId": sheet_id, "dimension": "COLUMNS", "startIndex": 0, "endIndex": width},
            }},
        ]})

    # ---------- порядок столбцов ----------

    def plan_columns(self) -> ColumnsPlan:
        """Смотрит шапки всех листов таблицы и решает, что с какими сделать.

        Все листы, а не только те, что пойдут в выгрузку: лист товара, по которому
        сейчас нет оплаченных заказов, тоже должен выглядеть как остальные.
        Трогаем только наши листы — где стоят те же столбцы, что в HEADERS,
        разве что без недавно добавленных (ADDED_HEADERS): недостающие допишем,
        порядок поправим, шапку возьмём под защиту, если её там ещё нет.
        Пустой лист и лист с другим набором столбцов остаются как есть.

        Запросов три на всю таблицу (при сотнях листов — чуть больше):
        список листов, шапки всех листов разом и их защищённые диапазоны.
        """
        worksheets = self._list_sheets()
        ranges = [absolute_range_name(w.title, "1:1") for w in worksheets]
        heads: list[dict] = []
        for start in range(0, len(ranges), HEADER_READ_BATCH):
            batch = ranges[start:start + HEADER_READ_BATCH]
            heads += self.sh.values_batch_get(batch)["valueRanges"]
        self._guarded = self._guarded_sheets()

        plan = ColumnsPlan()
        for w, head in zip(worksheets, heads, strict=True):
            first_row = [_as_text(c) for c in (head.get("values") or [[]])[0]]
            block = self._our_block(first_row)
            if block is None:
                plan.foreign[w.title] = first_row[:len(self.HEADERS)]
                continue
            missing = [h for h in self.HEADERS if h not in block]
            requests = self._add_columns(w, len(block), missing) if missing else []
            # недостающие встают сразу за нашими столбцами, а оттуда — на место
            requests += column_moves(w.id, block + missing, self.HEADERS)
            if requests:
                plan.fixes[w.title] = requests
            else:
                plan.in_order.append(w.title)
            if missing:
                plan.added[w.title] = missing
            if w.id not in self._guarded:
                plan.protect[w.title] = w.id
        return plan

    def _our_block(self, header: list[str]) -> list[str] | None:
        """Наши столбцы в начале шапки листа, или None, если лист не наш.

        Наш — это все столбцы HEADERS в любом порядке; на листе из прошлых
        выгрузок может не хватать недавно добавленных (ADDED_HEADERS).
        Что правее наших столбцов, нас не касается.
        """
        for absent_count in range(len(self.ADDED_HEADERS) + 1):
            size = len(self.HEADERS) - absent_count
            block = header[:size]
            if len(block) != size or len(set(block)) != size or not set(block) <= set(self.HEADERS):
                continue
            if set(self.HEADERS) - set(block) <= set(self.ADDED_HEADERS):
                return block
        return None

    def _add_columns(self, ws: gspread.Worksheet, at: int, names: list[str]) -> list[dict]:
        """Запросы, которые допишут на лист пустые столбцы names — начиная со
        столбца номер at (с нуля), то есть сразу за нашими, — и подпишут их в шапке.

        Столбцы именно вставляются, а не пишутся в свободные ячейки: если правее
        наших столбцов у владельца что-то своё, оно сдвинется вправо, а не затрётся.
        Оформление вставленные столбцы берут у соседа слева — как при «Вставить
        столбец справа» в самой таблице. Если же наши столбцы на листе последние
        (так у всех листов, что создала выгрузка), вставлять не между чем —
        сетка просто прирастает справа.
        """
        if ws.col_count > at:
            grow = {"insertDimension": {
                "range": {
                    "sheetId": ws.id,
                    "dimension": "COLUMNS",
                    "startIndex": at,
                    "endIndex": at + len(names),
                },
                "inheritFromBefore": True,
            }}
        else:
            grow = {"appendDimension": {"sheetId": ws.id, "dimension": "COLUMNS", "length": len(names)}}
        return [
            grow,
            {"updateCells": {
                "range": {
                    "sheetId": ws.id,
                    "startRowIndex": 0,
                    "endRowIndex": HEADER_ROWS,
                    "startColumnIndex": at,
                    "endColumnIndex": at + len(names),
                },
                "rows": [{"values": [_cell_data(name, HEADER_FORMAT) for name in names]}],
                "fields": HEADER_FIELDS,
            }},
        ]

    def _guarded_sheets(self) -> set[int]:
        """Листы (id), где строка шапки уже под защитой, — нашей или поставленной руками."""
        meta = self.sh.fetch_sheet_metadata(params={
            "fields": "sheets(properties(sheetId),protectedRanges(range))",
        })
        return {
            s["properties"]["sheetId"]
            for s in meta.get("sheets", [])
            if any(_guards_header(p) for p in s.get("protectedRanges", []))
        }

    def apply_columns(self, plan: ColumnsPlan) -> None:
        """Приводит листы к плану: столбцы — одним запросом на всю таблицу,
        потом защита шапок (_protect).

        batchUpdate у Google атомарный: если хоть один запрос в пачке не прошёл,
        не применяется ни один. Половины листов в новом порядке и половины
        в старом поэтому не бывает. Запросы внутри пачки выполняются по очереди,
        так что перестановка видит уже дописанные столбцы.
        """
        requests = [request for fixes in plan.fixes.values() for request in fixes]
        if requests:
            self.sh.batch_update({"requests": requests})
            # слепки строк этих листов сняты при старых столбцах, а размеры сетки
            # в кэше листов — до того, как столбцов прибавилось
            for title in plan.fixes:
                self._index_cache.pop(title, None)
            self._ws_cache.clear()
            self._list_sheets()
        if plan.protect:
            self._protect(plan.protect)

    def _check_header(self, title: str, header: list) -> None:
        """Падает, если столбцы на листе идут не так, как в HEADERS.

        Строки читаются и пишутся по номеру столбца. На листе с другой шапкой
        выгрузка вписала бы трек в Status и потеряла бы отметки владельца —
        лучше отказаться громко. Перестановку тех же столбцов к этому моменту
        уже исправил apply_columns, сюда доходит то, что переставить нельзя.
        """
        found = [_as_text(c) for c in header[:len(self.HEADERS)]]
        if found != self.HEADERS:
            shown = ", ".join(h for h in found if h) or "пусто"
            raise SheetLayoutError(
                f"лист «{title}»: столбцы не те, что ждёт выгрузка, — лист не трогаем, "
                f"чтобы не перепутать данные. Шапка на листе: {shown}"
            )

    def _read_sheet(self, ws: gspread.Worksheet) -> tuple[list[list[str]], list[list[dict | None]]]:
        """Значения и цвета ячеек наших столбцов (A — столбец последнего из HEADERS) — одним запросом.

        Раньше читали только значения (get_all_values), и цвета при перекладке
        оставались на месте. Отдельным запросом цвета не берём: Sheets API
        считает запросы, и второе чтение на каждый лист съело бы запас до лимита.

        Правее наших столбцов не читаем: те столбцы не наши, выгрузка их и не пишет.
        Строки — до последней, где есть значения, как отдаёт get_all_values;
        каждая дополнена до ширины HEADERS (хвостовые пустые ячейки Google не шлёт).
        """
        width = len(self.HEADERS)
        # Уже, чем наши столбцы, бывает только пустой лист от старой выгрузки
        # (столбцов тогда было меньше), а диапазон шире сетки Google не читает
        last_col = rowcol_to_a1(1, max(1, min(width, ws.col_count))).rstrip("0123456789")
        carried = ",".join(f"userEnteredFormat/{p.replace('.', '/')}" for p in ROW_FORMAT_FIELDS)
        meta = self.sh.fetch_sheet_metadata(params={
            "ranges": absolute_range_name(ws.title, f"A:{last_col}"),
            "includeGridData": "true",
            "fields": f"sheets(data(rowData(values(formattedValue,effectiveValue(numberValue),{carried}))))",
        })
        grids = (meta.get("sheets") or [{}])[0].get("data") or [{}]

        track_col = self.HEADERS.index(self.TRACK_HEADER)
        values: list[list[str]] = []
        colors: list[list[dict | None]] = []
        for row in grids[0].get("rowData", []):
            cells = (row.get("values") or [])[:width]
            cells = cells + [{}] * (width - len(cells))
            values.append([c.get("formattedValue", "") for c in cells])
            # Трек, вписанный руками, Google хранит числом, а показать может как
            # «1,02E+10» или с пробелами — берём само число, а не его вид
            number = (cells[track_col].get("effectiveValue") or {}).get("numberValue")
            if number is not None and float(number).is_integer():
                values[-1][track_col] = str(int(number))
            colors.append([_row_format(c) for c in cells])
        while values and not any(values[-1]):
            values.pop()
            colors.pop()
        return values, colors

    def index(self, title: str) -> dict[tuple[str, ...], SheetRow]:
        """Что на листе уже есть: ключ строки -> (номер строки, значения, цвета).

        Строки-разделители (пустые) сюда не попадают: у них нет номера заказа.
        Заодно сверяет шапку — см. _check_header.
        """
        if title not in self._index_cache:
            ws = self.ws(title)
            values, colors = self._read_sheet(ws)
            if values:
                self._check_header(title, values[0])
            else:
                # Лист есть, но совсем пустой: например, прошлая выгрузка создала
                # его и упала, не успев написать шапку. Оформляем как новый,
                # а не отказываемся.
                self._init_page(ws)
            rows = values[HEADER_ROWS:]
            self._body_len[title] = len(rows)
            id_col, track_col = self.HEADERS.index(self.ID_HEADER), self.HEADERS.index(self.TRACK_HEADER)
            self._tracks[title] = [
                (_as_text(row[id_col]), _as_text(row[track_col]))
                for row in rows if _as_text(row[id_col]) and _as_text(row[track_col])
            ]
            index: dict[tuple[str, ...], SheetRow] = {}
            for offset, row in enumerate(rows):
                key = self._key(row)
                # дубль (например, строка, вписанная руками) — держимся первой
                if key[0] and key not in index:
                    index[key] = (offset + HEADER_ROWS + 1, row, colors[offset + HEADER_ROWS])
            self._index_cache[title] = index
        return self._index_cache[title]

    def tracks(self) -> dict[str, list[str]]:
        """Треки из прочитанных листов: {номер заказа: треки всех его строк}."""
        found: dict[str, list[str]] = defaultdict(list)
        for pairs in self._tracks.values():
            for number, track in pairs:
                found[number].append(track)
        return dict(found)

    # ---------- строки ----------

    def _key(self, row: list[str]) -> tuple[str, ...]:
        """Ключ строки из её значений — по нему сверяемся с тем, что уже на листе."""
        parts = []
        for header in self.KEY_HEADERS:
            value = row[self.HEADERS.index(header)]
            # размер сравниваем без количества: «M» и «M × 2» — одна и та же строка
            parts.append(size_group(value) if header == "Размер" else _as_text(value))
        return tuple(parts)

    def _narrow(self, key: tuple[str, ...], level: tuple[str, ...]) -> tuple[str, ...]:
        """Ключ, урезанный до одной ступени лесенки."""
        return tuple(key[self.KEY_HEADERS.index(h)] for h in level)

    def _match(
        self,
        prepared: list[tuple[tuple[str, ...], list]],
        existing: dict[tuple[str, ...], SheetRow],
    ) -> tuple[dict[int, tuple[str, ...]], set[tuple[str, ...]]]:
        """Какая присланная строка какой строке листа соответствует.

        Идём по ступеням KEY_LEVELS от точной к грубой. На каждой ступени
        разбираем только то, что ещё не нашлось, и только среди строк, которые
        ещё никем не заняты. Поэтому правка цвета, веса или размера не плодит
        дубль: строка находится на более грубой ступени и перезаписывается,
        а строки, совпавшие точно, у неё не отобрать.

        Кандидаты внутри ступени разбираются по порядку строк на листе —
        порядок присланных строк тоже определён (их сортирует sheets_export),
        так что от прогона к прогону сопоставление одно и то же.

        Возвращает (номер присланной строки -> ключ строки листа, занятые ключи).
        """
        matched: dict[int, tuple[str, ...]] = {}
        claimed: set[tuple[str, ...]] = set()

        for level in self.KEY_LEVELS:
            leftovers = [i for i in range(len(prepared)) if i not in matched]
            if not leftovers:
                break

            buckets: dict[tuple[str, ...], list[tuple[str, ...]]] = defaultdict(list)
            for key in existing:
                if key not in claimed:
                    buckets[self._narrow(key, level)].append(key)

            for i in leftovers:
                candidates = buckets.get(self._narrow(prepared[i][0], level))
                if candidates:
                    found = candidates.pop(0)
                    matched[i] = found
                    claimed.add(found)

        return matched, claimed

    def key_of(self, data: dict) -> tuple[str, ...]:
        """Ключ строки выгрузки (dict по названиям столбцов) — тот же, что у строки листа."""
        return self._key([data.get(h, "") for h in self.HEADERS])

    def match(self, rows: list[dict], pool: dict[tuple[str, ...], SheetRow]) -> dict[int, tuple[str, ...]]:
        """Какие из строк выгрузки — это какие строки из pool (по той же лесенке ключей).

        Возвращает {номер строки в rows: ключ строки из pool}; каждая строка pool
        достаётся не больше чем одной строке rows.
        """
        matched, _ = self._match([self._row_for(data) for data in rows], pool)
        return matched

    def _row_for(self, data: dict, new_status: str | None = None) -> tuple[tuple[str, ...], list]:
        """Проверяет поля строки, раскладывает её по столбцам и считает ключ.

        new_status — Status, если строка окажется новой (по умолчанию NEW_ROW_STATUS);
        у найденной на листе строки он всё равно заменится тем, что там стоит.
        """
        unknown = set(data) - set(self.HEADERS)
        if unknown:
            raise KeyError(f"Неизвестные поля: {', '.join(sorted(unknown))}")

        # Пустое обязательное поле — это тихая беда: строку не с чем сопоставить,
        # и каждая выгрузка добавляла бы её заново. Лучше упасть сразу и громко.
        missing = [h for h in self.REQUIRED_HEADERS if not _as_text(data.get(h))]
        if missing:
            raise ValueError(f"В строке не заполнено: {', '.join(missing)}")

        row = [data.get(h, "") for h in self.HEADERS]
        status_col = self.HEADERS.index("Status")
        default = self.NEW_ROW_STATUS if new_status is None else new_status
        row[status_col] = data.get("Status") or default
        return self._key(row), row

    def _differs(self, current: list[str], desired: list) -> bool:
        """Разошлась ли строка с базой в тех столбцах, за которые отвечаем мы."""
        return any(
            _as_text(current[col]) != _as_text(desired[col])
            for col, header in enumerate(self.HEADERS)
            if header not in self.MANUAL_HEADERS
        )

    def _layout(
        self,
        ordered: list[tuple[list, list | None]],
        extra: list[tuple[list, list | None]],
        group_header: str | None,
    ) -> list[tuple[list, list | None]]:
        """Тело листа: строки в присланном порядке, между группами — пустая строка.

        Строка здесь — пара (значения, цвета ячеек): цвета едут вместе со строкой,
        у пустой строки-разделителя их нет.

        Группа — это значение столбца group_header (для листа товара «Размер»,
        для сводного — номер заказа). Разделитель ставится там, где оно меняется.
        None — без разделителей (архив «Выполненные»: строки идут подряд).

        Строки, которых в выгрузке больше нет, кладём в самый конец: удалять
        чужую работу выгрузка не должна, но и в отсортированной части им не место.
        """
        blank = [""] * len(self.HEADERS)
        column = self.HEADERS.index(group_header) if group_header else None

        body: list[tuple[list, list | None]] = []
        previous = None
        for row, colors in ordered:
            if column is not None:
                group = size_group(row[column]) if group_header == "Размер" else _as_text(row[column])
                if previous is not None and group != previous:
                    body.append((list(blank), None))
                previous = group
            body.append((row, colors))

        if extra:
            if body:
                body.append((list(blank), None))
            body.extend(extra)
        return body

    def _write_body(self, title: str, body: list[tuple[list, list | None]]) -> None:
        """Записывает тело листа одним запросом, затирая хвост прошлого прохода.

        Значения и цвета — вместе, одним updateCells: в каждой ячейке ставится
        цвет, приехавший со строкой, а где строке везти нечего (новый заказ,
        разделитель, хвост) — цвет снимается. Прочее оформление (шрифт,
        выравнивание) в маску BODY_FIELDS не входит, и запись его не трогает.
        """
        ws = self.ws(title)
        width = len(self.HEADERS)
        # добиваем пустыми строками до прежней длины — иначе после сортировки
        # внизу останутся строки (и их цвета), которых в новом теле уже нет
        tail = max(0, self._body_len.get(title, 0) - len(body))
        rows = body + [([""] * width, None) for _ in range(tail)]
        if not rows:
            return

        last = HEADER_ROWS + len(rows)
        self._ensure_grid(ws, last)
        self.sh.batch_update({"requests": [{
            "updateCells": {
                # индексы с нуля, конец не включается: строки 2..last, все наши столбцы
                "range": {
                    "sheetId": ws.id,
                    "startRowIndex": HEADER_ROWS,
                    "endRowIndex": last,
                    "startColumnIndex": 0,
                    "endColumnIndex": width,
                },
                "rows": [
                    {"values": [_cell_data(value, (colors or [None] * width)[col])
                                for col, value in enumerate(values)]}
                    for values, colors in rows
                ],
                "fields": BODY_FIELDS,
            }
        }]})
        # лист переложен — прежний слепок больше не описывает его
        self._index_cache.pop(title, None)
        self._body_len[title] = len(body)

    def _notes_elsewhere(self, title: str, key: tuple[str, ...]) -> list[str]:
        """Комментарии строки с этим ключом на других листах, из уже прочитанных
        в этом проходе. Выгрузка читает все свои листы ещё до архивов
        (sheets_export._push_sync), так что здесь видны все копии, которые уберёт архив."""
        note_col = self.HEADERS.index(self.NOTE_HEADER)
        return [
            index[key][1][note_col]
            for other, index in self._index_cache.items()
            if other != title and key in index
        ]

    def sync_orders(
        self,
        title: str,
        rows: list[dict],
        group_header: str | None = "Размер",
        *,
        carry_from: list[str] | tuple[str, ...] = (),
        carry_keys: dict[str, set[tuple[str, ...]]] | None = None,
        archive: bool = False,
        new_status: str | None = None,
    ) -> tuple[int, int, int]:
        """Перекладывает лист под присланные строки.

        Возвращает (добавлено, обновлено, переехало с других листов).

        Порядок строк — тот, в каком они пришли (сортирует их sheets_export);
        между сменой группы кладётся пустая строка. Отметка о пошиве, комментарий
        и цвета ячеек переезжают к своей строке по ключу, так что сортировка их
        не путает.

        Строка может переехать и с другого листа. carry_from — листы, где искать
        присланную строку, которой нет на этом: найденная приезжает со своими
        Status, комментарием и цветами, как при вырезании и вставке. carry_keys — {лист: ключи}:
        забирать с каждого листа только эти строки (для «Манибэка» — только
        отмеченные). По листам, а не просто по ключам: у строки товара и её копии
        на «Мультизаказе» ключ один, а отметка может стоять лишь на одной из них.
        archive=True — этот лист архив
        («Выполненные», «Манибэк»): строки, которые он забрал или которые в нём
        уже лежат, с листов, перекладываемых после него, убираются, а не уезжают
        им в хвост. Поэтому архивы перекладывают первыми: не записался архив —
        с остальных листов ещё ничего не убрано, и отметки владельца целы.
        Убирается только то, что действительно лежит в архиве; строка, вписанная
        руками, с тем же номером заказа, но своим размером остаётся на месте.
        Комментарии убираемых копий строки архив собирает к себе (_merge_notes).

        new_status — Status строки, которой не нашлось нигде (см. _row_for).

        На лист: одно чтение и одна запись тела целиком. Листы из carry_from
        читаются один раз за проход, их слепок потом достаётся их собственной
        перекладке.
        """
        if not rows and not self.exists(title):
            return 0, 0, 0  # убирать не из чего, а создавать пустой лист незачем

        on_sheet = self.index(title)  # заодно создаёт лист, если его ещё нет
        # что отсюда уже переехало в архив (или лежит там же) — этому листу не
        # принадлежит. У архива это строки, забранные архивом, переложенным раньше
        # («Манибэк» раньше «Выполненных»); свои строки архива сюда не попадают —
        # в _archived они окажутся только после его же записи.
        gone = self._moved_out[title] | (on_sheet.keys() & self._archived)
        if not rows and not gone:
            return 0, 0, 0  # заказов у листа нет, и убирать нечего — не перекладываем
        existing = {key: found for key, found in on_sheet.items() if key not in gone}

        prepared: list[tuple[tuple[str, ...], list]] = []
        seen: set[tuple[str, ...]] = set()
        for data in rows:
            key, row = self._row_for(data, new_status)
            if key in seen:
                continue  # один и тот же заказ дважды в одной пачке
            seen.add(key)
            prepared.append((key, row))

        matched, claimed = self._match(prepared, existing)

        # не нашлось здесь — ищем там, откуда строка могла переехать
        carried: dict[int, SheetRow] = {}
        for source in carry_from:
            leftovers = [i for i in range(len(prepared)) if i not in matched and i not in carried]
            if not leftovers:
                break
            if source == title or not self.exists(source):
                continue
            allowed = None if carry_keys is None else carry_keys.get(source, set())
            pool = {
                k: v for k, v in self.index(source).items()
                if k not in self._moved_out[source] and (allowed is None or k in allowed)
            }
            found_there, taken = self._match([prepared[i] for i in leftovers], pool)
            for j, key in found_there.items():
                carried[leftovers[j]] = pool[key]
            if archive:
                self._moved_out[source] |= taken

        note_col = self.HEADERS.index(self.NOTE_HEADER)
        id_col, track_col = self.HEADERS.index(self.ID_HEADER), self.HEADERS.index(self.TRACK_HEADER)
        ordered: list[tuple[list, list | None]] = []
        added = updated = moved = 0
        for i, (key, row) in enumerate(prepared):
            found = matched.get(i)
            source_row = existing[found] if found is not None else carried.get(i)
            colors = None  # новой строке везти нечего — без цвета
            if source_row is None:
                added += 1
            else:
                _, current, colors = source_row
                # отметку о пошиве и комментарий не выдумываем — переносим из таблицы
                for col, header in enumerate(self.HEADERS):
                    if header in self.MANUAL_HEADERS:
                        row[col] = current[col]
                if _as_text(row[id_col]) in self.keep_tracks and current[track_col]:
                    row[track_col] = current[track_col]
                if found is None:
                    moved += 1
                elif self._differs(current, row):
                    updated += 1
            if archive:
                # Копии этой строки на других листах (у заказа из нескольких товаров
                # она есть и на листе товара, и на «Мультизаказе») исчезнут, как только
                # архив запишется. Status берём у одной, а комментарии — со всех:
                # иначе написанное на «Мультизаказе» пропало бы вместе с его строкой.
                row[note_col] = _merge_notes([row[note_col], *self._notes_elsewhere(title, key)])
            ordered.append((row, colors))

        # то, что было на листе, но в выгрузку не попало: отменённый заказ,
        # строка, вписанная руками. Не наше дело её удалять — сдвигаем вниз
        # (вместе с её цветами). Кроме переехавшего в архив — оно уже там.
        extra = [(values, colors) for key, (_, values, colors) in existing.items() if key not in claimed]

        self._write_body(title, self._layout(ordered, extra, group_header))
        if archive:
            # записалось — теперь эти строки живут здесь, остальным листам их не держать
            self._archived |= {key for key, _ in prepared}
        self.synced[title] = [row for row, _ in ordered]
        return added, updated, moved

    def add_order(self, title: str, data: dict) -> bool:
        """Один заказ на лист товара.

        False — такой заказ на листе уже есть: второй строки он не получит,
        обновятся наши столбцы в существующей (ключ строки — см. KEY_HEADERS).

        Порядок остальных строк при этом не восстанавливается: разложить лист
        по размерам можно только зная все строки сразу, а тут их одна. Этим
        занимается sync_orders, который зовёт полная выгрузка.
        """
        existing = self.index(title)
        key, row = self._row_for(data)
        matched, _ = self._match([(key, row)], existing)
        found = matched.get(0)

        if found is None:
            self.ws(title).append_row(row, value_input_option=VALUE_INPUT)
            self._index_cache.pop(title, None)
            return True

        # строка остаётся на своём месте, поэтому её цвета трогать незачем
        row_number, current, _ = existing[found]
        for col, header in enumerate(self.HEADERS):
            if header in self.MANUAL_HEADERS:
                row[col] = current[col]
        if self._differs(current, row):
            self.ws(title).update(
                values=[row],
                range_name=f"A{row_number}:{rowcol_to_a1(row_number, len(self.HEADERS))}",
                value_input_option=VALUE_INPUT,
            )
            self._index_cache.pop(title, None)
        return False
