"""Тест расчёта доставки СДЭК. К сайту не подключён.

Меняй константы ниже и запускай из корня репозитория:
    python sandbox/cdek/cdek_test.py

Ключи берутся из .env в корне репо (CDEK_CLIENT_ID / CDEK_CLIENT_SECRET).
Все сырые ответы СДЭК складываются в sandbox/cdek/out/*.json — их можно открыть
и посмотреть, какие поля вообще приходят.

Как устроен расчёт:
    1. POST /oauth/token                  — токен на час
    2. GET  /deliverypoints?code=NSK46    — офис отправки -> код города отправки
    3. GET  /location/suggest/cities      — название города -> код города СДЭК
    4. POST /calculator/tarifflist        — все тарифы разом: цена + срок
    5. POST /calculator/tariff            — один тариф подробно: страховка, расчётный вес, даты
    6. GET  /deliverypoints?city_code=... — все ПВЗ/постаматы города (для выбора пункта)
"""

# ============================ НАСТРОЙКИ ============================

# Адрес пункта СДЭК, как его написал бы покупатель. Скрипт сам найдёт город,
# проверит, есть ли там пункт по такому адресу, и посчитает цену.
# "" — режим адреса выключен, берётся CITY.
ADDRESS = "Россия, Казань, Академика Лаврентьева 11"

CITY = "Челябинск"      # куда (если ADDRESS пустой); можно начало названия: «Челяб»
CITY_INDEX = 0          # если городов нашлось несколько — какой брать (номер из списка «ещё нашлось»)

ORIGIN_OFFICE = "NSK46"  # откуда: код офиса СДЭК (NSK46 — Новосибирск, Московская 97)

# Корзина. Строка = товар, как он будет храниться в БД:
#   (вес г, длина см, ширина см, высота см, количество)
# Упаковка: всё стопкой — длина/ширина по самому большому товару, высоты и веса складываются.
CART = [
    (300, 45, 34, 2, 1),
    # (300, 45, 34, 2, 2),   # ещё две такие же вещи
    # (700, 40, 30, 5, 1),   # вещь потолще
]
PACKAGING_G = 0          # вес самой упаковки, г (фирменные пакеты + внешний), если хочешь учесть отдельно

# Упаковка от СДЭК в офисе — платная доп. услуга, попадает в цену. "" — своя упаковка.
# PACKAGE_A_3_LIGHT_EXPRESS (А3), PACKAGE_A_2_LIGHT_EXPRESS (А2), COURIER_PACKAGE_A2,
# CARTON_BOX_XS / CARTON_BOX_S / CARTON_BOX_M ... — полный список в apidoc.cdek.ru, «Дополнительные услуги»
CDEK_PACKAGE = ""
MARGIN_WEIGHT_PCT = 10   # запас на погрешность по весу, %
MARGIN_HEIGHT_CM = 1     # запас по высоте стопки, см

MARKUP_RUB = 100         # наценка к цене СДЭК — это видит покупатель
ROUND_TO_RUB = 10        # цену для покупателя округлять вверх до N ₽ (1 — не округлять)

QTY_TABLE = 8            # таблица «N штук первого товара из CART -> цена»; 0 — не выводить

INSURANCE_RUB = 0        # объявленная стоимость для страховки; 0 — без страховки

SHOW_ALL_TARIFFS = False  # False — только «от офиса» (сдаём в ПВЗ сами), True — все режимы
TARIFF_CODE = None        # тариф для подробного расчёта; None — самый дешёвый склад→склад

SHOW_POINTS = False      # вывести список ПВЗ и постаматов города
POINTS_FILTER = ""       # фильтр пунктов по адресу/коду/метро, напр. "Труда"; "" — все
PVZ_CODE = ""            # код одного пункта, чтобы вывести его целиком, напр. "CHEL37"

# ===================================================================

import json
import sys
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
OUT = HERE / "out"
API = "https://api.cdek.ru/v2"

# Режимы доставки. «Склад» = офис/ПВЗ СДЭК.
MODES = {
    1: "дверь → дверь",
    2: "дверь → склад",
    3: "склад → дверь",
    4: "склад → склад",
    6: "дверь → постамат",
    7: "склад → постамат",
}
# Мы сами относим посылку в офис — значит, нужны только режимы «со склада».
FROM_OFFICE = {3, 4, 7}


def load_env() -> dict[str, str]:
    env = {}
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


class Cdek:
    def __init__(self, client_id: str, client_secret: str):
        self.http = httpx.Client(timeout=30)
        r = self.http.post(
            f"{API}/oauth/token",
            data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret},
        )
        r.raise_for_status()
        self.headers = {"Authorization": f"Bearer {r.json()['access_token']}"}

    def call(self, name: str, method: str, path: str, *, params=None, body=None):
        """Запрос + сохранение запроса и ответа в out/<name>.json."""
        r = self.http.request(method, f"{API}{path}", params=params, json=body, headers=self.headers)
        try:
            data = r.json()
        except ValueError:
            data = r.text
        OUT.mkdir(exist_ok=True)
        (OUT / f"{name}.json").write_text(
            json.dumps(
                {"request": {"method": method, "path": path, "params": params, "body": body},
                 "status": r.status_code, "response": data},
                ensure_ascii=False, indent=2,
            ),
            encoding="utf-8",
        )
        if r.status_code >= 400 or (isinstance(data, dict) and data.get("errors")):
            errors = data.get("errors") if isinstance(data, dict) else data
            sys.exit(f"СДЭК {r.status_code} на {path}: {errors}")
        return data


def rub(x) -> str:
    return f"{x:,.2f} ₽".replace(",", " ").replace(".00 ", " ")


def package(cart=None) -> dict:
    """Корзина -> одно место для СДЭК.

    Стопкой: длина и ширина — по самому большому товару, высоты складываются.
    Вес — сумма + упаковка, сверху запас на погрешность.
    """
    cart = CART if cart is None else cart
    length = max(l for _, l, _, _, _ in cart)
    width = max(w for _, _, w, _, _ in cart)
    height = sum(h * q for _, _, _, h, q in cart) + MARGIN_HEIGHT_CM
    weight = (sum(g * q for g, _, _, _, q in cart) + PACKAGING_G) * (1 + MARGIN_WEIGHT_PCT / 100)
    return {"weight": round(weight), "length": length, "width": width, "height": max(1, round(height))}


def services() -> list[dict]:
    """Доп. услуги СДЭК: страховка и упаковка — СДЭК сам добавит их стоимость в total_sum."""
    out = []
    if INSURANCE_RUB:
        out.append({"code": "INSURANCE", "parameter": str(INSURANCE_RUB)})
    if CDEK_PACKAGE:
        out.append({"code": CDEK_PACKAGE, "parameter": "1"})  # parameter — количество
    return out


def customer_price(cdek_sum: float) -> int:
    """Цена СДЭК -> цена для покупателя: + наценка, округление вверх."""
    total = cdek_sum + MARKUP_RUB
    return int(-(-total // ROUND_TO_RUB) * ROUND_TO_RUB)


def volume_g(pkg: dict) -> int:
    """Объёмный вес в граммах: Д*Ш*В/5000 кг."""
    return round(pkg["length"] * pkg["width"] * pkg["height"] / 5)


# ---- разбор адреса ----------------------------------------------------------
#
# У СДЭК нет метода «проверь адрес пункта». Есть только список пунктов города,
# и у каждого адрес строкой: «ул. Лаврентьева, 11». Покупатель же пишет как
# угодно: «Академика Лаврентьева 11», «ул Лаврентьева д.11». Поэтому сравниваем
# не строки целиком, а дом (должен совпасть точно) и слова улицы (нестрого).

# Слова, которые не несут смысла при сравнении
STOP = {
    "россия", "рф", "г", "город", "ул", "улица", "пр", "пр-т", "проспект", "пер", "переулок",
    "ш", "шоссе", "б-р", "бульвар", "пл", "площадь", "наб", "набережная", "мкр", "микрорайон",
    "д", "дом", "тракт", "проезд", "пр-д",
}


def tokens(s: str) -> list[str]:
    s = s.lower().replace("ё", "е")
    for ch in ",.;:()\"«»":
        s = s.replace(ch, " ")
    return [t for t in s.split() if t not in STOP]


def house_of(toks: list[str]) -> str | None:
    """Номер дома — первое слово с цифрой: «11», «16а», «35к1»."""
    return next((t for t in toks if any(c.isdigit() for c in t)), None)


def street_words(toks: list[str]) -> list[str]:
    """Слова улицы — буквенные, от 3 символов, до номера дома."""
    out = []
    for t in toks:
        if any(c.isdigit() for c in t):
            break
        if len(t) >= 3:
            out.append(t)
    return out


def same_word(a: str, b: str) -> bool:
    # «лаврентьева» ~ «лаврентьев»: разные окончания, общая основа
    n = min(len(a), len(b), 6)
    return a[:n] == b[:n]


def match_point(street_text: str, point: dict) -> tuple[int, bool, bool]:
    """(сколько слов улицы СДЭК нашлось у покупателя, все ли нашлись, совпал ли дом)."""
    mine = tokens(street_text)
    theirs = tokens(point["location"]["address"])
    their_words = street_words(theirs)
    hit = sum(1 for w in their_words if any(same_word(w, m) for m in street_words(mine)))
    return hit, bool(their_words) and hit == len(their_words), house_of(mine) == house_of(theirs)


def resolve_city_from_address(cdek: "Cdek", address: str) -> tuple[dict, str, list[dict]]:
    """Ищем, какая часть адреса — город. Возвращаем (город, остаток адреса, все города с таким именем)."""
    parts = [p.strip() for p in address.split(",") if p.strip()]
    for i, part in enumerate(parts):
        if part.lower().replace("ё", "е") in ("россия", "рф"):
            continue
        name = part.removeprefix("г.").removeprefix("г ").strip()
        found = cdek.call("2_city_suggest", "GET", "/location/suggest/cities",
                          params={"name": name, "country_code": "RU"})
        # Берём только точное совпадение названия: «Казань», а не «Казанская»
        exact = [c for c in found if c["full_name"].split(",")[0].lower() == name.lower()]
        if not exact:
            continue
        rest = ", ".join(parts[:i] + parts[i + 1:])
        # Одноимённых городов бывает несколько — если в адресе есть регион, он решает
        rest_l = rest.lower()
        by_region = [c for c in exact if any(w in c["full_name"].lower() for w in tokens(rest_l) if len(w) > 4)]
        street = ", ".join(parts[i + 1:])
        # Если регион однозначно выбрал город — тёзки уже не важны
        return (by_region or exact)[0], street, (by_region if len(by_region) == 1 else exact)
    sys.exit(f"Не нашёл город в адресе «{address}». Разделяй части запятыми: «Казань, ул. ..., 11»")


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")

    env = load_env()
    if not env.get("CDEK_CLIENT_ID") or not env.get("CDEK_CLIENT_SECRET"):
        sys.exit("В .env нет CDEK_CLIENT_ID / CDEK_CLIENT_SECRET")
    cdek = Cdek(env["CDEK_CLIENT_ID"], env["CDEK_CLIENT_SECRET"])

    pkg = package()
    packages = [pkg]

    # --- откуда -----------------------------------------------------------
    origin = cdek.call("1_origin", "GET", "/deliverypoints", params={"code": ORIGIN_OFFICE})
    if not origin:
        sys.exit(f"Офис {ORIGIN_OFFICE} не найден")
    origin = origin[0]
    from_code = origin["location"]["city_code"]
    print(f"\nОТКУДА  {origin['code']}: {origin['location']['city']}, {origin['location']['address']}"
          f"  (код города {from_code})")
    if not origin.get("is_reception"):
        print("        ! этот офис НЕ принимает посылки")

    # --- куда -------------------------------------------------------------
    point = None  # пункт, найденный по ADDRESS
    if ADDRESS:
        city, street, same_name = resolve_city_from_address(cdek, ADDRESS)
        to_code = city["code"]
        print(f"АДРЕС   «{ADDRESS}»")
        print(f"КУДА    {city['full_name']}  (код города {to_code})")
        if len(same_name) > 1:
            print(f"        ! городов с таким названием {len(same_name)}, взят первый. "
                  f"Чтобы выбрать другой, допиши регион в адрес: «Казань, Татарстан, ...»")

        points = cdek.call("5_points", "GET", "/deliverypoints", params={"city_code": to_code, "type": "ALL"})
        scored = sorted(((match_point(street, p), p) for p in points),
                        key=lambda x: (x[0][1] and x[0][2], x[0][2], x[0][0]), reverse=True)
        exact = [p for (hit, all_words, house), p in scored if all_words and house]
        print(f"        пунктов в городе {len(points)}, ищу «{street}»")
        if exact:
            point = exact[0]
            loc = point["location"]
            print(f"\nПУНКТ НАЙДЕН  {point['code']} ({'постамат' if point['type'] == 'POSTAMAT' else 'ПВЗ'})")
            print(f"  у СДЭК записан как: {loc['address']}")
            print(f"  полный адрес:       {loc.get('address_full')}")
            print(f"  часы:               {point.get('work_time')}")
            if point.get("address_comment"):
                print(f"  как найти:          {point['address_comment']}")
            if len(exact) > 1:
                print(f"  ! подходит ещё: {', '.join(p['code'] + ' ' + p['location']['address'] for p in exact[1:])}")
        elif not points:
            print("\nПУНКТ НЕ НАЙДЕН — в этом городе у СДЭК вообще нет пунктов (только курьер, если есть тариф)")
        else:
            similar = [x for x in scored if x[0][0] or x[0][2]][:5]
            print("\nПУНКТ НЕ НАЙДЕН — по такому адресу СДЭК в этом городе нет. "
                  + ("Похожие:" if similar else "Похожих тоже нет (POINTS_FILTER / SHOW_POINTS — весь список)."))
            for (hit, all_words, house), p in similar:
                why = ", ".join(w for w, ok in (("улица", hit), ("дом", house)) if ok)
                print(f"  {p['code']:<9} {p['location']['address']:<40} совпало: {why}")
            print("  (цена ниже — для города в целом, она от пункта не зависит)")
    else:
        cities = cdek.call("2_city_suggest", "GET", "/location/suggest/cities",
                           params={"name": CITY, "country_code": "RU"})
        if not cities:
            sys.exit(f"Город «{CITY}» не найден")
        city = cities[min(CITY_INDEX, len(cities) - 1)]
        to_code = city["code"]
        print(f"КУДА    {city['full_name']}  (код города {to_code})")
        if len(cities) > 1:
            others = "; ".join(f"[{i}] {c['full_name']}" for i, c in enumerate(cities[:6]) if c is not city)
            print(f"        ещё нашлось: {others}  -> CITY_INDEX")

    # --- вес --------------------------------------------------------------
    # СДЭК считает по большему из реального и объёмного; объёмный = Д*Ш*В/5000 кг
    vol_g = volume_g(pkg)
    items = sum(q for *_, q in CART)
    print(f"ПОСЫЛКА {items} шт. -> {pkg['weight']} г, {pkg['length']}x{pkg['width']}x{pkg['height']} см "
          f"(с запасом +{MARGIN_WEIGHT_PCT}% веса, +{MARGIN_HEIGHT_CM} см)")
    print(f"        объёмный вес {vol_g} г, считать будут по {max(vol_g, pkg['weight'])} г")

    # --- все тарифы --------------------------------------------------------
    base = {"type": 1, "from_location": {"code": from_code}, "to_location": {"code": to_code}, "packages": packages}
    tariffs = cdek.call("3_tarifflist", "POST", "/calculator/tarifflist", body=base).get("tariff_codes", [])
    shown = tariffs if SHOW_ALL_TARIFFS else [t for t in tariffs if t["delivery_mode"] in FROM_OFFICE]
    shown.sort(key=lambda t: (t["delivery_mode"], t["delivery_sum"]))

    print(f"\nТАРИФЫ ({'все' if SHOW_ALL_TARIFFS else 'только от офиса'}, {len(shown)} из {len(tariffs)}; * — самый дешёвый в режиме)")
    print(f"  {'код':>4}  {'режим':<17} {'цена':>11}  {'дней':>5}  название")
    seen_modes = set()
    for t in shown:
        mark = "*" if t["delivery_mode"] not in seen_modes else " "
        seen_modes.add(t["delivery_mode"])
        print(f"{mark} {t['tariff_code']:>4}  {MODES.get(t['delivery_mode'], t['delivery_mode']):<17} "
              f"{rub(t['delivery_sum']):>11}  {t['period_min']:>2}-{t['period_max']:<2}  {t['tariff_name']}")

    # --- один тариф подробно ----------------------------------------------
    code = TARIFF_CODE
    if code is None:
        # Пункт — постамат? Тогда тариф «склад → постамат», иначе «склад → склад»
        mode = 7 if point and point["type"] == "POSTAMAT" else 4
        office = sorted((t for t in tariffs if t["delivery_mode"] == mode), key=lambda t: t["delivery_sum"])
        code = office[0]["tariff_code"] if office else None
    if code:
        body = {**base, "tariff_code": code, "services": services()}
        d = cdek.call("4_tariff", "POST", "/calculator/tariff", body=body)
        ins = next((s["total_sum"] for s in d.get("services", []) if s["code"] == "INSURANCE"), 0)
        pack = next((s["total_sum"] for s in d.get("services", []) if s["code"] == CDEK_PACKAGE), None)
        name = next((t["tariff_name"] for t in tariffs if t["tariff_code"] == code), "?")
        dates = d.get("delivery_date_range") or {}
        print(f"\nПОДРОБНО тариф {code} «{name}»")
        print(f"  доставка      {rub(d['delivery_sum'])}")
        print(f"  страховка     {rub(ins)}" + (f"  (с {rub(INSURANCE_RUB)})" if INSURANCE_RUB else "  (INSURANCE_RUB, чтобы посчитать)"))
        if CDEK_PACKAGE:
            print(f"  упаковка СДЭК {rub(pack or 0)}  ({CDEK_PACKAGE})")
        print(f"  ИТОГО СДЭК    {rub(d['total_sum'])}")
        print(f"  ПОКУПАТЕЛЮ    {rub(customer_price(d['total_sum']))}  (+{MARKUP_RUB} ₽, округление до {ROUND_TO_RUB} ₽)")
        print(f"  расчётный вес {d.get('weight_calc')} г")
        print(f"  срок          {d['period_min']}-{d['period_max']} дн., ориентировочно {dates.get('min')} – {dates.get('max')}")

    # --- сколько вещей -> сколько стоит --------------------------------------
    if QTY_TABLE and code:
        g1, l1, w1, h1, _ = CART[0]
        print(f"\nЦЕНА ОТ КОЛИЧЕСТВА (тариф {code}, товар {g1} г, {l1}x{w1}x{h1} см, стопкой, с запасом)")
        print(f"  {'шт':>3}  {'вес':>7}  {'высота':>6}  {'объёмный':>8}  {'считают':>8}  {'СДЭК':>8}  {'покупателю':>10}")
        for n in range(1, QTY_TABLE + 1):
            p = package([(g1, l1, w1, h1, n)])
            r = cdek.call("6_qty", "POST", "/calculator/tariff",
                          body={**base, "tariff_code": code, "packages": [p], "services": services()})
            print(f"  {n:>3}  {p['weight']:>5} г  {p['height']:>3} см  {volume_g(p):>6} г  "
                  f"{r.get('weight_calc'):>6} г  {rub(r['total_sum']):>8}  {rub(customer_price(r['total_sum'])):>10}")

    # --- пункты выдачи -----------------------------------------------------
    if SHOW_POINTS or PVZ_CODE or POINTS_FILTER:
        points = cdek.call("5_points", "GET", "/deliverypoints", params={"city_code": to_code, "type": "ALL"})
        pvz = sum(1 for p in points if p["type"] == "PVZ")
        print(f"\nПУНКТЫ в городе: всего {len(points)} (ПВЗ {pvz}, постаматов {len(points) - pvz})")

        if PVZ_CODE:
            p = next((p for p in points if p["code"].lower() == PVZ_CODE.lower()), None)
            if not p:
                sys.exit(f"Пункт {PVZ_CODE} не найден в этом городе")
            print(json.dumps(p, ensure_ascii=False, indent=2))
            return

        if POINTS_FILTER:
            q = POINTS_FILTER.lower()
            points = [p for p in points if q in " ".join(
                [p["code"], p["location"]["address"], p.get("nearest_metro_station") or "", p.get("name") or ""]).lower()]
            print(f"  по «{POINTS_FILTER}» нашлось {len(points)}")

        max_kg = max(vol_g, pkg["weight"]) / 1000
        for p in sorted(points, key=lambda p: (p["type"], p["location"]["address"])):
            kind = "постамат" if p["type"] == "POSTAMAT" else "ПВЗ"
            warn = "  ! не влезет по весу" if p.get("weight_max") and max_kg > p["weight_max"] else ""
            print(f"  {p['code']:<9} {kind:<8} {p['location']['address']:<45} {p.get('work_time', '')}{warn}")

    print(f"\nСырые ответы: {OUT}")


if __name__ == "__main__":
    main()
