"""Тестовый стенд: выбор пункта выдачи СДЭК на карте всей России. К сайту не подключён.

    python sandbox/cdek/stand.py
    -> http://127.0.0.1:8765

Город не вводится вообще: человек двигает карту (или ищет улицу/город/код,
или жмёт «рядом со мной»), кликает по пункту — и сразу видит цену.

Как устроено (так же стоило бы сделать на сайте):
  * При старте сервер скачивает ВСЕ пункты СДЭК по России одним запросом
    (~10 тыс., ~18 МБ) и кэширует в out/points_all.json на сутки.
  * Браузеру отдаётся урезанный список (код, тип, координаты, город, адрес) —
    около 1 МБ. Подробности пункта — отдельным запросом по клику.
  * Цена считается ТОЛЬКО на сервере и только для кода пункта, который есть
    в кэше: калькулятор СДЭК чужой/несуществующий код не проверяет.

Посылка, наценка, упаковка, офис отправки — из констант cdek_test.py.
"""

import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import cdek_test as cfg
from cdek_test import Cdek, load_env

HERE = Path(__file__).resolve().parent
CACHE = cfg.OUT / "points_all.json"
CACHE_TTL = 24 * 3600
PORT = 8765

ENV = load_env()
_client: Cdek | None = None
_client_at = 0.0


def cdek() -> Cdek:
    """Токен живёт час — пересоздаём клиента раз в 50 минут."""
    global _client, _client_at
    if _client is None or time.time() - _client_at > 50 * 60:
        _client = Cdek(ENV["CDEK_CLIENT_ID"], ENV["CDEK_CLIENT_SECRET"])
        _client_at = time.time()
    return _client


def load_points() -> list[dict]:
    if CACHE.exists() and time.time() - CACHE.stat().st_mtime < CACHE_TTL:
        print(f"Пункты из кэша {CACHE}")
        return json.loads(CACHE.read_text(encoding="utf-8"))
    print("Скачиваю все пункты СДЭК по России (~18 МБ)...")
    t = time.time()
    r = cdek().http.get(f"{cfg.API}/deliverypoints", params={"country_code": "RU", "type": "ALL"},
                        headers=cdek().headers, timeout=120)
    r.raise_for_status()
    points = r.json()
    cfg.OUT.mkdir(exist_ok=True)
    CACHE.write_text(json.dumps(points, ensure_ascii=False), encoding="utf-8")
    print(f"  {len(points)} пунктов за {time.time() - t:.1f} с")
    return points


PKG = cfg.package()


def fits(p: dict) -> bool:
    kg = max(PKG["weight"], cfg.volume_g(PKG)) / 1000
    if p.get("weight_max") and kg > p["weight_max"]:
        return False
    cells = p.get("dimensions")
    if cells:
        mine = sorted([PKG["length"], PKG["width"], PKG["height"]], reverse=True)
        return any(all(a <= b for a, b in zip(mine, sorted([c["depth"], c["width"], c["height"]], reverse=True)))
                   for c in cells)
    return True


# Только пункты, где выдают посылки
ALL = [p for p in load_points() if p.get("is_handout", True) and p["location"].get("latitude")]
BY_CODE = {p["code"]: p for p in ALL}
# Урезанный список для карты: [код, тип(0 ПВЗ/1 постамат), lat, lon, город, адрес, влезает(0/1)]
COMPACT = json.dumps([
    [p["code"], int(p["type"] == "POSTAMAT"), round(p["location"]["latitude"], 5),
     round(p["location"]["longitude"], 5), p["location"].get("city", ""), p["location"]["address"], int(fits(p))]
    for p in ALL
], ensure_ascii=False, separators=(",", ":")).encode("utf-8")

ORIGIN = BY_CODE.get(cfg.ORIGIN_OFFICE) or cdek().call("stand_origin", "GET", "/deliverypoints",
                                                       params={"code": cfg.ORIGIN_OFFICE})[0]
_tarifflist_cache: dict[int, tuple[float, list]] = {}


def quote(code: str) -> dict:
    point = BY_CODE.get(code)
    if point is None:
        # Это и есть проверка «адреса»: пункт должен быть в списке СДЭК
        return {"error": f"Пункта {code} нет в списке СДЭК"}
    to_code = point["location"]["city_code"]
    from_code = ORIGIN["location"]["city_code"]
    base = {"type": 1, "from_location": {"code": from_code}, "to_location": {"code": to_code}, "packages": [PKG]}

    # Список тарифов в город — кэшируем на час, он одинаков для всех пунктов города
    cached = _tarifflist_cache.get(to_code)
    if not cached or time.time() - cached[0] > 3600:
        cached = (time.time(), cdek().call("stand_tarifflist", "POST", "/calculator/tarifflist", body=base)
                  .get("tariff_codes", []))
        _tarifflist_cache[to_code] = cached
    mode = 7 if point["type"] == "POSTAMAT" else 4
    options = sorted((t for t in cached[1] if t["delivery_mode"] == mode), key=lambda t: t["delivery_sum"])
    if not options:
        return {"error": f"В этот город нет тарифа «{cfg.MODES[mode]}»"}
    tariff = options[0]

    body = {**base, "tariff_code": tariff["tariff_code"], "services": cfg.services(),
            "shipment_point": ORIGIN["code"], "delivery_point": code}
    d = cdek().call("stand_tariff", "POST", "/calculator/tariff", body=body)
    return {
        "point": point,
        "fits": fits(point),
        "tariff": {"code": tariff["tariff_code"], "name": tariff["tariff_name"]},
        "cdek_sum": d["total_sum"],
        "services": d.get("services", []),
        "customer_price": cfg.customer_price(d["total_sum"]),
        "period": [d["period_min"], d["period_max"]],
        "dates": d.get("delivery_date_range"),
        "weight_calc": d.get("weight_calc"),
        "order_payload": {"cdek_city_code": to_code, "cdek_point_code": code, "tariff_code": tariff["tariff_code"]},
    }


def info() -> dict:
    return {
        "origin": f"{ORIGIN['code']}, {ORIGIN['location']['city']}, {ORIGIN['location']['address']}",
        "package": PKG,
        "volume_g": cfg.volume_g(PKG),
        "items": sum(q for *_, q in cfg.CART),
        "markup": cfg.MARKUP_RUB,
        "cdek_package": cfg.CDEK_PACKAGE,
        "points": len(ALL),
    }


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, data: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self) -> None:
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            if url.path in ("/", "/index.html"):
                self._send(200, (HERE / "stand.html").read_bytes(), "text/html; charset=utf-8")
            elif url.path == "/api/points":
                self._send(200, COMPACT, "application/json; charset=utf-8")
            elif url.path == "/api/info":
                self._json(info())
            elif url.path == "/api/quote":
                self._json(quote(q.get("code", "")))
            else:
                self._json({"error": "not found"}, 404)
        except BaseException as e:  # cdek_test.Cdek.call при ошибке СДЭК делает sys.exit
            self._json({"error": f"{type(e).__name__}: {e}"}, 500)

    def log_message(self, fmt, *args) -> None:
        if "/api/quote" in self.path:
            print(f"  {self.path}")


if __name__ == "__main__":
    print(f"Пунктов выдачи: {len(ALL)}. Посылка: {PKG}")
    print(f"Стенд: http://127.0.0.1:{PORT}  (Ctrl+C — остановить)")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
