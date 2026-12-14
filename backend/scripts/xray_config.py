"""Конфиг xray для прокси к Telegram — из ссылки vless://, как её отдаёт 3x-ui.

Сервер стоит в России, и api.telegram.org оттуда напрямую не открывается.
Поэтому запросы к Telegram идут через контейнер tg-proxy (xray): внутри
docker-сети он слушает HTTP-прокси, а наружу ходит по VLESS на зарубежный сервер.
Всё остальное (Т-Банк, СДЭК, Google, почта) идёт напрямую, мимо прокси.

Ссылка — в .env как TG_PROXY_URL, не в коде: репозиторий публичный, а по
ссылке через этот сервер мог бы ходить кто угодно.

Ссылки нет — прокси никуда не пускает, а в логе tg-proxy-config об этом
громкая строка. Раньше в этом случае он ходил напрямую: на сервере ссылку
забыли вписать, и это выглядело как «прокси работает, а Telegram молчит».

Ссылку не разбирает сам xray — он понимает только свой JSON. Поэтому перед
стартом tg-proxy этот скрипт один раз превращает ссылку в config.json и
кладёт его в общий том (см. сервис tg-proxy-config в компоузе).

Запуск руками — посмотреть, что получится:
    TG_PROXY_URL='vless://...' python -m backend.scripts.xray_config -
"""

import json
import os
import sys
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

# Порт HTTP-прокси внутри docker-сети. Наружу не публикуется: в compose у tg-proxy нет ports
LISTEN_PORT = 8080


def outbound_from_vless(url: str) -> dict:
    """vless://uuid@host:port?параметры#имя -> outbound xray."""
    parts = urlsplit(url)
    if parts.scheme != "vless":
        raise ValueError(f"ожидалась ссылка vless://, а пришло {parts.scheme}://")
    if not parts.username or not parts.hostname or not parts.port:
        raise ValueError("в ссылке нет uuid, адреса или порта")

    # parse_qs сам раскодирует %2F и прочее; берём первое значение каждого параметра
    q = {key: values[0] for key, values in parse_qs(parts.query).items()}

    user = {"id": unquote(parts.username), "encryption": q.get("encryption", "none")}
    if q.get("flow"):
        user["flow"] = q["flow"]

    stream: dict = {"network": q.get("type", "tcp")}
    security = q.get("security", "none")
    stream["security"] = security
    if security == "reality":
        stream["realitySettings"] = {
            "serverName": q.get("sni", ""),
            "fingerprint": q.get("fp", "chrome"),
            "publicKey": q["pbk"],
            "shortId": q.get("sid", ""),
            "spiderX": q.get("spx", "/"),
        }
    elif security == "tls":
        stream["tlsSettings"] = {
            "serverName": q.get("sni", parts.hostname),
            "fingerprint": q.get("fp", "chrome"),
        }
    elif security != "none":
        raise ValueError(f"security={security} этот скрипт не умеет")

    return {
        "tag": "vless",
        "protocol": "vless",
        "settings": {
            "vnext": [{"address": parts.hostname, "port": parts.port, "users": [user]}],
        },
        "streamSettings": stream,
    }


def build_config(url: str) -> dict:
    # Без ссылки — blackhole, а не «напрямую»: из России напрямую Telegram не
    # открывается, и такой прокси выглядел бы рабочим, а сообщения бы не доходили.
    # Контейнер при этом не падает — иначе `docker compose up` ругался бы на весь стек
    outbound = outbound_from_vless(url) if url else {"tag": "block", "protocol": "blackhole"}
    return {
        "log": {"loglevel": "warning"},
        "inbounds": [
            {"tag": "http-in", "listen": "0.0.0.0", "port": LISTEN_PORT, "protocol": "http"},
        ],
        "outbounds": [outbound],
    }


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit("использование: python -m backend.scripts.xray_config <путь к config.json | ->")
    url = os.environ.get("TG_PROXY_URL", "").strip()
    try:
        config = build_config(url)
    except (ValueError, KeyError) as e:
        # Ненулевой код остановит запуск tg-proxy — лучше так, чем прокси,
        # который молча не работает. Сам backend от tg-proxy не зависит
        sys.exit(f"[tg-proxy] не удалось разобрать TG_PROXY_URL: {e}")

    text = json.dumps(config, ensure_ascii=False, indent=2)
    if sys.argv[1] == "-":
        print(text)
        return
    path = Path(sys.argv[1])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if not url:
        print(f"[tg-proxy] !!! TG_PROXY_URL в .env не задан — Telegram работать НЕ будет. "
              f"Впиши ссылку vless:// из 3x-ui и пересоздай tg-proxy-config. Конфиг-заглушка: {path}")
        return
    server = config["outbounds"][0]["settings"]["vnext"][0]
    print(f"[tg-proxy] конфиг записан в {path}, Telegram пойдёт через {server['address']}:{server['port']}")


if __name__ == "__main__":
    main()
