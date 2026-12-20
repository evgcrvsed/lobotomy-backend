"""Приведение всех листов Google-таблицы к GoogleSheet.HEADERS и защита их шапок.

Выгрузка делает это сама в начале каждого прохода, так что запускать скрипт
не обязательно. Он нужен, чтобы заранее увидеть, что и на каких листах
поменяется (допишутся недостающие столбцы, переставятся столбцы, шапка
возьмётся под защиту), или сделать это сразу, не дожидаясь кнопки в админке.

Без --apply ничего не меняет — только показывает план.

Запуск на сервере (после того как туда приехал новый код):
    docker compose exec sheets-worker python -m backend.scripts.sheets_columns
    docker compose exec sheets-worker python -m backend.scripts.sheets_columns --apply

До деплоя запускать нельзя: старый код читает листы по старым столбцам и при
первой же выгрузке перепутал бы данные.
"""

import argparse

from backend.config import settings
from backend.services.sheets_export import configuration_problem
from backend.services.sheets_service import GoogleSheet


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--apply",
        action="store_true",
        help="поменять листы (без флага — только показать, что будет)",
    )
    args = parser.parse_args()

    problem = configuration_problem()
    if problem is not None:
        raise SystemExit(f"Выгрузка не настроена: {problem}")

    sheet = GoogleSheet(
        settings.google_sheets_key_file,
        settings.google_sheets_id,
        timeout=settings.sheets_request_timeout_seconds,
    )
    plan = sheet.plan_columns()

    print("Нужные столбцы, по порядку:")
    print("  " + " | ".join(GoogleSheet.HEADERS))
    print()
    for title in plan.in_order:
        print(f"  «{title}» — столбцы уже как надо")
    for title, requests in plan.fixes.items():
        what = []
        if title in plan.added:
            what.append("дописать " + ", ".join(f"«{h}»" for h in plan.added[title]))
        moves = sum("moveDimension" in r for r in requests)
        if moves:
            what.append(f"переставить столбцы ({moves})")
        print(f"  «{title}» — {', '.join(what)}")
    for title, header in plan.foreign.items():
        reason = "незнакомая шапка: " + ", ".join(h for h in header if h) if any(header) else "пустой лист"
        print(f"  «{title}» — не трогаем, {reason}")
    if plan.protect:
        print()
        print("Шапку взять под защиту: " + ", ".join(f"«{t}»" for t in plan.protect))
    print()

    changed = plan.fixes.keys() | plan.protect.keys()
    if not changed:
        print("Менять нечего.")
        return
    if not args.apply:
        print(f"Ничего не изменено. Листов к изменению: {len(changed)} — запустите с --apply")
        return

    sheet.apply_columns(plan)
    print(f"Готово: поменяно листов — {len(changed)}.")


if __name__ == "__main__":
    main()
