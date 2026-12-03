"""Выбор пункта СДЭК из списка — так, как это делал бы покупатель на сайте.

    python sandbox/cdek/cdek_pick.py

1. Вводишь город -> СДЭК подсказывает варианты (тёзок выбираешь по номеру).
2. Видишь все пункты города. Можно сузить поиском по улице/метро/коду.
3. Вводишь номер пункта -> подробности пункта и цена доставки до него.

Откуда и какая посылка — берётся из настроек cdek_test.py (ORIGIN_OFFICE, WEIGHT_G, ...).
"""

import sys

import cdek_test as cfg
from cdek_test import MODES, Cdek, load_env, rub

PAGE = 25  # сколько пунктов показывать за раз


def ask(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except EOFError:  # закончился ввод (Ctrl+Z / конец pipe)
        sys.exit(0)


def fits(point: dict, pkg: dict) -> bool:
    """Влезает ли посылка: вес пункта и, у постаматов, размеры ячеек."""
    kg = max(pkg["weight"], pkg["length"] * pkg["width"] * pkg["height"] / 5) / 1000
    if point.get("weight_max") and kg > point["weight_max"]:
        return False
    cells = point.get("dimensions")
    if cells:
        mine = sorted([pkg["length"], pkg["width"], pkg["height"]], reverse=True)
        return any(
            all(a <= b for a, b in zip(mine, sorted([c["depth"], c["width"], c["height"]], reverse=True)))
            for c in cells
        )
    return True


def choose_city(cdek: Cdek) -> dict | None:
    name = ask("\nГород (q — выход): ")
    if name.lower() in ("q", "й", ""):
        return None
    cities = cdek.call("pick_city", "GET", "/location/suggest/cities", params={"name": name, "country_code": "RU"})
    if not cities:
        print("  СДЭК не знает такого города")
        return choose_city(cdek)
    if len(cities) == 1:
        return cities[0]
    for i, c in enumerate(cities[:10], 1):
        print(f"  {i:>2}. {c['full_name']}")
    n = ask("Какой? [1]: ") or "1"
    return cities[int(n) - 1] if n.isdigit() and 1 <= int(n) <= min(len(cities), 10) else cities[0]


def show(points: list[tuple[int, dict]], pkg: dict) -> None:
    for n, p in points[:PAGE]:
        kind = "постамат" if p["type"] == "POSTAMAT" else "ПВЗ"
        metro = f" · м. {p['nearest_metro_station']}" if p.get("nearest_metro_station") else ""
        bad = "  [не влезет]" if not fits(p, pkg) else ""
        print(f"  {n:>3}. {p['location']['address']:<42} {kind:<8} {p['code']}{metro}{bad}")
    if len(points) > PAGE:
        print(f"  ... и ещё {len(points) - PAGE}. Сузь поиском.")


def choose_point(points: list[dict], pkg: dict) -> dict | None:
    # Номер — позиция в полном списке, поэтому при поиске номера не меняются
    numbered = list(enumerate(points, 1))
    shown = numbered
    show(shown, pkg)
    while True:
        s = ask("\nНомер пункта, или текст для поиска (пусто — весь список, b — другой город): ")
        if s.lower() in ("b", "и"):
            return None
        if s.isdigit() and 1 <= int(s) <= len(points):
            return points[int(s) - 1]
        q = s.lower().replace("ё", "е")
        shown = [
            (n, p) for n, p in numbered
            if q in " ".join([p["code"], p["location"]["address"], p.get("nearest_metro_station") or "",
                              p.get("address_comment") or ""]).lower().replace("ё", "е")
        ]
        print(f"  найдено {len(shown)}")
        show(shown, pkg)


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stdin.reconfigure(encoding="utf-8")

    env = load_env()
    cdek = Cdek(env["CDEK_CLIENT_ID"], env["CDEK_CLIENT_SECRET"])
    pkg = cfg.package()  # корзина из настроек cdek_test.py (CART)

    origin = cdek.call("pick_origin", "GET", "/deliverypoints", params={"code": cfg.ORIGIN_OFFICE})[0]
    from_code = origin["location"]["city_code"]
    print(f"Отправка из {origin['code']} ({origin['location']['city']}, {origin['location']['address']}), "
          f"посылка {pkg['weight']} г, {pkg['length']}x{pkg['width']}x{pkg['height']} см")

    while True:
        city = choose_city(cdek)
        if city is None:
            return
        to_code = city["code"]
        print(f"\n{city['full_name']} (код {to_code})")

        # Цена от пункта не зависит — считаем один раз на город
        tariffs = cdek.call("pick_tarifflist", "POST", "/calculator/tarifflist", body={
            "type": 1, "from_location": {"code": from_code}, "to_location": {"code": to_code}, "packages": [pkg],
        }).get("tariff_codes", [])
        cheapest = {}
        for t in sorted(tariffs, key=lambda t: t["delivery_sum"]):
            cheapest.setdefault(t["delivery_mode"], t)
        for mode in (4, 7, 3):
            if mode in cheapest:
                t = cheapest[mode]
                print(f"  {MODES[mode]:<17} {rub(t['delivery_sum']):>9}  {t['period_min']}-{t['period_max']} дн.")

        points = cdek.call("pick_points", "GET", "/deliverypoints", params={"city_code": to_code, "type": "ALL"})
        points = [p for p in points if p.get("is_handout", True)]  # только те, где выдают посылки
        points.sort(key=lambda p: (p["type"] == "POSTAMAT", p["location"]["address"]))  # ПВЗ сверху
        if not points:
            print("  В этом городе нет пунктов выдачи СДЭК — только курьер.")
            continue
        print(f"\nПунктов выдачи: {len(points)}")

        point = choose_point(points, pkg)
        if point is None:
            continue

        mode = 7 if point["type"] == "POSTAMAT" else 4
        t = cheapest.get(mode)
        if t:
            # Точный расчёт до конкретного пункта: shipment_point — где сдаём,
            # delivery_point — где заберут. По документации это уточняет сроки.
            # ВАЖНО: несуществующий код СДЭК молча игнорирует, а код из другого
            # города — подставляет и считает до того города. Поэтому сам код
            # проверяем по списку пунктов (мы его и так из списка взяли).
            exact = cdek.call("pick_tariff_point", "POST", "/calculator/tariff", body={
                "type": 1, "tariff_code": t["tariff_code"],
                "from_location": {"code": from_code}, "to_location": {"code": to_code},
                "shipment_point": origin["code"], "delivery_point": point["code"],
                "packages": [pkg],
            })
            t = {**t, "delivery_sum": exact["total_sum"],
                 "period_min": exact["period_min"], "period_max": exact["period_max"]}
        loc = point["location"]
        print("\n" + "=" * 60)
        print(f"ВЫБРАН {point['code']} — {'постамат' if point['type'] == 'POSTAMAT' else 'пункт выдачи'}")
        print(f"  адрес:      {loc.get('address_full')}")
        print(f"  часы:       {point.get('work_time')}")
        if point.get("nearest_metro_station"):
            print(f"  метро:      {point['nearest_metro_station']}")
        if point.get("address_comment"):
            print(f"  как найти:  {point['address_comment']}")
        if not fits(point, pkg):
            print("  ! посылка сюда НЕ влезет")
        if t:
            print(f"  доставка:   СДЭК {rub(t['delivery_sum'])} -> покупателю {rub(cfg.customer_price(t['delivery_sum']))}, "
                  f"{t['period_min']}-{t['period_max']} дн. (тариф {t['tariff_code']} «{t['tariff_name']}»)")
        else:
            print(f"  ! нет тарифа {MODES[mode]} в этот город")
        print("  -> в заказ уходит: "
              f"city_code={to_code}, point_code={point['code']}, tariff_code={t['tariff_code'] if t else None}")
        print("=" * 60)


if __name__ == "__main__":
    main()
