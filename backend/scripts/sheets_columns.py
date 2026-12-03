"""Перестановка столбцов на всех листах Google-таблицы под GoogleSheet.HEADERS.

Выгрузка делает это сама в начале каждого прохода, так что запускать скрипт
не обязательно. Он нужен, чтобы заранее увидеть, что и на каких листах
переставится, или переставить сразу, не дожидаясь кнопки в админке.

Без --apply ничего не меняет — только показывает план.

Запуск на сервере (после того как туда приехал код с новым порядком):
    docker compose exec sheets-worker python -m backend.scripts.sheets_columns
    docker compose exec sheets-worker python -m backend.scripts.sheets_columns --apply

До деплоя переставлять нельзя: старый код читает листы по старому порядку
столбцов и при первой же выгрузке перепутал бы данные.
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
        help="переставить столбцы (без флага — только показать, что будет)",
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

    print("Нужный порядок столбцов:")
    print("  " + " | ".join(GoogleSheet.HEADERS))
    print()
    for title in plan.in_order:
        print(f"  уже как надо        «{title}»")
    for title, moves in plan.moves.items():
        print(f"  переставить ({len(moves):>2})    «{title}»")
    for title, header in plan.foreign.items():
        reason = "незнакомая шапка: " + ", ".join(h for h in header if h) if any(header) else "пустой лист"
        print(f"  не трогаем          «{title}» — {reason}")
    print()

    if not plan.moves:
        print("Переставлять нечего.")
        return
    if not args.apply:
        print(f"Ничего не изменено. Переставить на {len(plan.moves)} листах: запустите с --apply")
        return

    sheet.apply_columns(plan)
    print(f"Готово: столбцы переставлены на {len(plan.moves)} листах.")


if __name__ == "__main__":
    main()
