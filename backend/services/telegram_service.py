"""Уведомления в Telegram-чат магазина: пришла оплата — в чат уходит заказ.

Отправка «по возможности»: Telegram недоступен, прокси лёг, токен не задан —
пишем строку в лог и идём дальше. Оплату из-за этого не откатываем и ошибку
наверх не бросаем: иначе Т-Банк не получил бы «OK» и слал уведомление снова.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from html import escape

import httpx

from backend.config import settings
from backend.models import DeliveryMethod, Order

API_URL = "https://api.telegram.org"
# Через VLESS-прокси коннект дольше обычного, но вебхук банка держать вечно нельзя
TIMEOUT_SECONDS = 15
# Время заказа — московское, как в админке и в письме покупателю
MOSCOW = timezone(timedelta(hours=3))


def _rub(value: int) -> str:
    return f"{value:,}".replace(",", " ") + " ₽"


def format_paid_order(order: Order, method: DeliveryMethod | None, *, manual: bool = False) -> str:
    """Текст уведомления (HTML-разметка Telegram). Всё, что ввёл покупатель, экранируется."""
    title = "💸 Новый оплаченный заказ"
    if manual:
        title += " (отмечен вручную)"
    lines = [f"<b>{title}</b>", f"№ <code>{escape(order.number)}</code> — <b>{_rub(order.total)}</b>", ""]

    for item in order.items:
        size = f", {escape(item.size)}" if item.size else ""
        qty = f" × {item.qty}" if item.qty != 1 else ""
        lines.append(f"• {escape(item.name)}{size}{qty} — {_rub(item.price * item.qty)}")
    if order.delivery_price:
        lines.append(f"• Доставка — {_rub(order.delivery_price)}")
    lines.append("")

    if order.full_name:
        lines.append(f"👤 {escape(order.full_name)}")
    contacts = [c for c in (order.phone, order.email) if c]
    if contacts:
        lines.append("📞 " + escape(", ".join(contacts)))

    # Поле в модели — label («СДЭК»), а не name: на name уведомление падало
    # на каждом заказе (найдено 15.12.2026), а тест с фейковым объектом этого не ловил
    delivery = method.label if method is not None else order.delivery_method
    where = ", ".join(p for p in (order.country, order.city) if p)
    lines.append(f"🚚 {escape(delivery)}" + (f" — {escape(where)}" if where else ""))
    point = order.pickup_point or order.address
    if point:
        lines.append(f"📍 {escape(point)}")

    if order.paid_at:
        lines.append("")
        lines.append(f"🕒 {order.paid_at.astimezone(MOSCOW):%d.%m.%Y %H:%M} МСК")
    return "\n".join(lines)


async def send_message(text: str, *, silent: bool = False) -> bool:
    """Шлёт сообщение в чат магазина. True — дошло; ошибки только в лог.

    silent — без звука и уведомления, как «Отправить без звука» в Telegram.
    """
    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        return False
    url = f"{API_URL}/bot{settings.telegram_bot_token}/sendMessage"
    payload = {
        "chat_id": settings.telegram_chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "disable_notification": silent,
    }
    try:
        async with httpx.AsyncClient(
            proxy=settings.telegram_proxy or None, timeout=TIMEOUT_SECONDS,
        ) as client:
            response = await client.post(url, json=payload)
    except httpx.HTTPError as e:
        # Токен в адресе запроса — в лог не выводим ни URL, ни repr запроса
        via = "через прокси" if settings.telegram_proxy else "напрямую"
        print(f"[telegram] не удалось достучаться до Telegram ({via}): {type(e).__name__}: {e}")
        return False

    if response.status_code != 200:
        # description от Telegram объясняет причину: «chat not found»,
        # «bot was kicked», «Unauthorized» (неверный токен) и т.п.
        try:
            reason = response.json().get("description", response.text)
        except ValueError:
            reason = response.text
        print(f"[telegram] Telegram ответил {response.status_code}: {reason}")
        return False
    return True


# Файл до 45 МБ: у Bot API потолок 50 МБ на загрузку, запас — на обёртку multipart
DOCUMENT_LIMIT_BYTES = 45 * 1024 * 1024
# 45 МБ через VLESS — это минуты, а не секунды, как у текста
DOCUMENT_TIMEOUT = httpx.Timeout(connect=TIMEOUT_SECONDS, read=600, write=600, pool=TIMEOUT_SECONDS)
# Сколько раз ждать, если Telegram сказал «слишком часто» (429)
FLOOD_RETRIES = 5


async def send_document(path, *, caption: str = "", silent: bool = False) -> bool:
    """Шлёт файл в чат магазина. True — дошло; ошибки только в лог.

    На 429 (в группу — около 20 сообщений в минуту) ждём столько, сколько
    Telegram просит в retry_after, и пробуем снова.
    """
    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        return False
    url = f"{API_URL}/bot{settings.telegram_bot_token}/sendDocument"
    data = {
        "chat_id": settings.telegram_chat_id,
        "caption": caption,
        "parse_mode": "HTML",
        # multipart-поля — строки, а Telegram понимает "true"/"false"
        "disable_notification": "true" if silent else "false",
    }
    content = await asyncio.to_thread(path.read_bytes)

    for _ in range(FLOOD_RETRIES):
        try:
            async with httpx.AsyncClient(proxy=settings.telegram_proxy or None, timeout=DOCUMENT_TIMEOUT) as client:
                response = await client.post(url, data=data, files={"document": (path.name, content)})
        except httpx.HTTPError as e:
            print(f"[telegram] файл {path.name} не ушёл: {type(e).__name__}: {e}")
            return False
        if response.status_code == 429:
            wait = response.json().get("parameters", {}).get("retry_after", 30)
            print(f"[telegram] Telegram просит паузу {wait} с перед {path.name}")
            await asyncio.sleep(wait + 1)
            continue
        if response.status_code != 200:
            try:
                reason = response.json().get("description", response.text)
            except ValueError:
                reason = response.text
            print(f"[telegram] файл {path.name}: Telegram ответил {response.status_code}: {reason}")
            return False
        return True
    print(f"[telegram] файл {path.name} не ушёл: Telegram так и не дал отправить (429)")
    return False


# На старте tg-proxy может подниматься одновременно с backend (backend от него
# не зависит) — поэтому несколько попыток с паузой, а не одна
STARTUP_ATTEMPTS = 6
STARTUP_RETRY_SECONDS = 10


async def announce_startup() -> bool:
    """«Бот запущен» в чат магазина — при каждом старте backend-контейнера.

    Заодно проверка всей цепочки: токен, чат, прокси. Если сообщение после
    деплоя не пришло — уведомления об оплатах тоже не дойдут, и причина в логе
    backend по строкам [telegram].
    """
    if not settings.telegram_bot_token:
        print("[telegram] TELEGRAM_BOT_TOKEN не задан — уведомления в Telegram выключены")
        return False
    now = datetime.now(MOSCOW)
    text = f"✅ <b>Бот запущен</b>\n🕒 {now:%d.%m.%Y %H:%M} МСК"
    for attempt in range(1, STARTUP_ATTEMPTS + 1):
        if await send_message(text):
            print("[telegram] сообщение о запуске отправлено")
            return True
        if attempt < STARTUP_ATTEMPTS:
            await asyncio.sleep(STARTUP_RETRY_SECONDS)
    print(f"[telegram] сообщение о запуске так и не ушло после {STARTUP_ATTEMPTS} попыток")
    return False
