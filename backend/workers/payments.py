"""Отдельный процесс сверки оплат с Т-Банком.

Оплата засчитывается по уведомлению банка, но 13.10.2026 уведомление не пришло
вовсе: платёж в банке CONFIRMED, а заказ у нас неоплаченный. Этот процесс раз
в пару минут сам спрашивает банк о свежих неоплаченных платежах (GetState)
и засчитывает те, о которых банк промолчал. Подробности — payment_reconcile.

Устроен как cdek-воркер: тот же образ, общая база, схемой не владеет.

Запуск:
    python -m backend.workers.payments
"""

import asyncio
import signal
from contextlib import suppress

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from backend.config import settings
from backend.database import AsyncSessionLocal, engine
from backend.errors import setup_logging
from backend.services.payment_reconcile import poll_forever

# Ждём не просто таблицу, а колонку со ссылкой на оплату: её досоздаёт backend
# на старте, и до этого запросы к журналу попыток падали бы
REQUIRED_TABLE = "payment_attempts"
REQUIRED_COLUMN = "payment_url"
SCHEMA_WAIT_SECONDS = 180
SCHEMA_RETRY_SECONDS = 3
# Как часто просыпается ненастроенный воркер — просто чтобы поймать сигнал
IDLE_SLEEP_SECONDS = 3600


async def wait_for_schema() -> bool:
    """Ждёт, пока backend поднимет базу и досоздаст колонки.

    DDL здесь принципиально не выполняем: владелец схемы один — веб-приложение.
    False — не дождались за отведённое время.
    """
    waited = 0
    while waited < SCHEMA_WAIT_SECONDS:
        try:
            async with AsyncSessionLocal() as db:
                found = await db.scalar(
                    text(
                        "SELECT 1 FROM information_schema.columns "
                        "WHERE table_name = :table AND column_name = :column"
                    ),
                    {"table": REQUIRED_TABLE, "column": REQUIRED_COLUMN},
                )
            if found is not None:
                if waited:
                    print(f"[reconcile] база готова (ждали {waited} с)")
                return True
            reason = f"колонки {REQUIRED_TABLE}.{REQUIRED_COLUMN} ещё нет"
        except (SQLAlchemyError, OSError) as e:
            # база ещё не поднялась — это норма в первые секунды после compose up
            reason = f"база недоступна: {type(e).__name__}"

        if waited == 0:
            print(f"[reconcile] жду backend — {reason}")
        await asyncio.sleep(SCHEMA_RETRY_SECONDS)
        waited += SCHEMA_RETRY_SECONDS

    print(f"[reconcile] backend не поднял схему за {SCHEMA_WAIT_SECONDS} с — выходим")
    return False


async def idle_forever(reason: str) -> None:
    """Живём, но ничего не делаем — см. одноимённую функцию в cdek-воркере."""
    print(f"{reason} — воркер простаивает, работать не с чем")
    while True:
        await asyncio.sleep(IDLE_SLEEP_SECONDS)


def install_shutdown(task: asyncio.Task) -> None:
    """SIGTERM от `docker stop` превращаем в отмену задачи.

    Прерванный посреди прохода платёж просто проверится в следующий раз:
    засчитывание идемпотентно, повторный CONFIRMED заказ не испортит.
    """
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        # add_signal_handler не поддерживается на Windows — там достаточно KeyboardInterrupt
        with suppress(NotImplementedError, AttributeError):
            loop.add_signal_handler(sig, task.cancel)


async def main() -> None:
    setup_logging(settings.debug)

    if not settings.tinkoff_terminal_key:
        # Оплата выключена — сверять нечего. Не выходим: иначе
        # restart: unless-stopped поднимал бы контейнер по кругу
        task = asyncio.create_task(idle_forever("[reconcile] не задан TINKOFF_TERMINAL_KEY"))
    else:
        if not await wait_for_schema():
            raise SystemExit(1)
        task = asyncio.create_task(poll_forever())
    install_shutdown(task)
    try:
        await task
    except asyncio.CancelledError:
        print("[reconcile] остановка по сигналу")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    with suppress(KeyboardInterrupt):
        asyncio.run(main())
