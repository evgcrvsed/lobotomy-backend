"""Какие треки из Google-таблицы перенесёт на сайт ближайшая синхронизация.

Только показывает: ни в таблицу, ни в базу ничего не пишет. Сам перенос делает
кнопка синхронизации в админке.

Запуск на сервере (после того как туда приехал новый код):
    docker compose exec sheets-worker python -m backend.scripts.sheets_tracks
"""

import asyncio

from backend.database import AsyncSessionLocal, engine
from backend.services.sheets_export import EXPORTED_STATUSES, configuration_problem, open_sheet
from backend.services.sheets_tracks import import_tracks


async def main() -> None:
    problem = configuration_problem()
    if problem is not None:
        raise SystemExit(f"Выгрузка не настроена: {problem}")

    sheet = open_sheet()
    plan = sheet.plan_columns()
    for title in plan.in_order:
        sheet.index(title)
    for title in plan.fixes:
        print(f"«{title}» пропущен: столбцы поправит сама синхронизация")

    in_sheet = sheet.tracks()
    async with AsyncSessionLocal() as db:
        result = await import_tracks(db, in_sheet, EXPORTED_STATUSES, apply=False)
    await engine.dispose()

    print(f"Заказов с треком в таблице: {len(in_sheet)}")
    print(f"Перенесётся на сайт (покупателям уйдут письма с треком): {len(result.taken)}")
    for number, track in result.taken.items():
        print(f"  {number}: {track}")
    if result.lines():
        print("Посмотрите сами:")
        for line in result.lines():
            print(f"  {line}")
    print("Ничего не изменено.")


if __name__ == "__main__":
    asyncio.run(main())
