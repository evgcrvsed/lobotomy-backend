"""Полный бэкап магазина в Telegram-чат: база целиком + все файлы из static/.

Запускается сам при каждом старте backend (см. lifespan в main.py) — сервер
перезапускается каждое утро, так что это ежедневный бэкап. Каждый раз полный,
с нуля: из одного бэкапа можно поднять магазин на пустом сервере.

Что входит:
- дамп базы (pg_dump, SQL в gzip): товары, заказы, пользователи, промокоды,
  настройки витрины, журнал оплат — всё;
- static/ целиком: картинки, загруженные через админку (static/images),
  и оригиналы, отложенные скриптом сжатия (static/originals).

Чего НЕТ: .env и secrets/ — ключи банка, СДЭК, Google. Слать их в чат нельзя,
их надо хранить отдельно.

Telegram принимает от бота файлы до 50 МБ, поэтому картинки идут несколькими
zip-архивами по ~45 МБ (каждый распаковывается сам по себе), а дамп базы, если
вдруг вырастет больше, режется на части .partNN.

Бэкап уходит без звука (disable_notification) — чат не пищит каждое утро.
Со звуком только сбои: «не собрался» и «неполный» — их нельзя пропустить.

Руками:
    docker exec lobotomy-backend python -m backend.scripts.backup            # собрать и отправить
    docker exec lobotomy-backend python -m backend.scripts.backup --dry-run /tmp/b   # только собрать в папку
"""

import asyncio
import shutil
import sys
import tempfile
import zipfile
from datetime import datetime
from html import escape
from pathlib import Path

from backend.config import settings
from backend.services.telegram_service import (
    DOCUMENT_LIMIT_BYTES,
    MOSCOW,
    send_document,
    send_message,
)

# В группу Telegram пускает около 20 сообщений в минуту — держимся ниже
PAUSE_BETWEEN_FILES_SECONDS = 3.5
# Запас на заголовки zip (имя файла записано дважды + служебные поля)
ZIP_ENTRY_OVERHEAD = 200


def _mb(size: int) -> str:
    return f"{size / 1024 / 1024:.1f} МБ"


async def dump_database(dest: Path) -> None:
    """pg_dump всей базы в SQL, сжатый gzip.

    --clean --if-exists: дамп сам удаляет таблицы перед созданием, поэтому его
    можно накатить и на базу, где backend уже успел создать пустую схему.
    --no-owner: не завязываемся на имя владельца на старом сервере.
    """
    # pg_dump понимает обычный адрес postgresql://, без драйвера asyncpg
    url = settings.database_url.replace("+asyncpg", "", 1)
    proc = await asyncio.create_subprocess_exec(
        "pg_dump", "--dbname", url, "--clean", "--if-exists", "--no-owner",
        "--compress", "6", "--file", str(dest),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        # Пароля в тексте ошибки pg_dump нет — только хост и причина
        raise RuntimeError(f"pg_dump завершился с кодом {proc.returncode}: {stderr.decode(errors='replace').strip()}")


def split_file(path: Path, limit: int) -> list[Path]:
    """Больше лимита — режем на .part01, .part02…; склеиваются обратно через cat."""
    if path.stat().st_size <= limit:
        return [path]
    parts = []
    with path.open("rb") as src:
        index = 1
        while chunk := src.read(limit):
            part = path.with_name(f"{path.name}.part{index:02d}")
            part.write_bytes(chunk)
            parts.append(part)
            index += 1
    path.unlink()
    return parts


def pack_static(static_dir: Path, out_dir: Path, stamp: str, limit: int) -> tuple[list[Path], int, int, list[str]]:
    """static/ -> несколько zip по limit байт. Возвращает (архивы, число файлов, их объём, пропущенные).

    Без сжатия (ZIP_STORED): картинки уже сжаты (WebP/JPEG), gzip их не уменьшит,
    а время потратит. Пути внутри архива — от static/: images/…, originals/….
    """
    files = sorted(p for p in static_dir.rglob("*") if p.is_file() and p.name != ".gitkeep")
    archives: list[Path] = []
    skipped: list[str] = []
    total = 0
    current: zipfile.ZipFile | None = None
    current_size = 0

    for path in files:
        size = path.stat().st_size
        name = path.relative_to(static_dir).as_posix()
        entry = size + ZIP_ENTRY_OVERHEAD + 2 * len(name.encode())
        if entry > limit:
            # Одна картинка больше 45 МБ — в Telegram не пролезет ни в каком архиве
            skipped.append(f"{name} ({_mb(size)})")
            continue
        if current is None or current_size + entry > limit:
            if current is not None:
                current.close()
            archive = out_dir / f"lobotomy-static-{stamp}-{len(archives) + 1:02d}.zip"
            archives.append(archive)
            current = zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED)
            current_size = 0
        current.write(path, name)
        current_size += entry
        total += size
    if current is not None:
        current.close()

    # «-01of03» в имени — сразу видно, все ли части на месте
    if len(archives) > 1:
        renamed = []
        for i, archive in enumerate(archives, 1):
            target = archive.with_name(f"lobotomy-static-{stamp}-{i:02d}of{len(archives):02d}.zip")
            archive.rename(target)
            renamed.append(target)
        archives = renamed
    count = len(files) - len(skipped)
    return archives, count, total, skipped


async def build(out_dir: Path) -> dict:
    """Собирает все файлы бэкапа в out_dir. Ничего не отправляет."""
    stamp = datetime.now(MOSCOW).strftime("%Y-%m-%d_%H-%M")
    db_file = out_dir / f"lobotomy-db-{stamp}.sql.gz"
    await dump_database(db_file)
    db_size = db_file.stat().st_size
    db_parts = await asyncio.to_thread(split_file, db_file, DOCUMENT_LIMIT_BYTES)
    archives, count, total, skipped = await asyncio.to_thread(
        pack_static, settings.static_dir, out_dir, stamp, DOCUMENT_LIMIT_BYTES,
    )
    return {
        "stamp": stamp, "db_parts": db_parts, "db_size": db_size,
        "archives": archives, "static_count": count, "static_size": total, "skipped": skipped,
    }


def restore_help(db_split: bool) -> str:
    db_cmd = (
        "cat lobotomy-db-*.part* | gunzip -c | docker exec -i lobotomy-db psql -U postgres -d lobotomy"
        if db_split
        else "gunzip -c lobotomy-db-*.sql.gz | docker exec -i lobotomy-db psql -U postgres -d lobotomy"
    )
    steps = [
        "<b>Как восстановить с нуля</b> (файлы этого бэкапа — в одну папку на сервере):",
        "1. Склонировать backend и frontend, положить <code>.env</code> и <code>secrets/</code> — их в бэкапе нет",
        "2. <code>docker compose up -d db</code>",
        f"3. База: <code>{escape(db_cmd)}</code>",
        "   (ошибку про transaction_timeout можно не замечать — это pg_dump новее сервера)",
        "4. <code>docker compose up -d</code>",
        '5. Картинки: <code>for f in lobotomy-static-*.zip; do unzip -o "$f" -d static_restore; done</code>',
        "   затем <code>docker cp static_restore/. lobotomy-backend:/app/static/</code>",
    ]
    return "\n".join(steps)


async def run_backup() -> bool:
    """Собирает бэкап во временной папке и шлёт в чат. True — все файлы дошли."""
    with tempfile.TemporaryDirectory(prefix="lobotomy-backup-") as tmp:
        try:
            info = await build(Path(tmp))
        except Exception as e:  # noqa: BLE001 — бэкап не должен ронять backend
            print(f"[backup] не удалось собрать бэкап: {type(e).__name__}: {e}")
            await send_message(f"⚠️ <b>Бэкап не собрался</b>\n<code>{escape(str(e))[:3000]}</code>")
            return False

        files = info["db_parts"] + info["archives"]
        lines = [
            f"🗄 <b>Бэкап {escape(info['stamp'])}</b>",
            f"База: {_mb(info['db_size'])}" + (f" ({len(info['db_parts'])} части)" if len(info["db_parts"]) > 1 else ""),
            f"Картинки и файлы: {info['static_count']} шт., {_mb(info['static_size'])} в {len(info['archives'])} архив(ах)",
            f"Всего файлов сейчас придёт: {len(files)}",
        ]
        if info["skipped"]:
            lines.append("⚠️ Не влезли в лимит Telegram (50 МБ), их в бэкапе нет: " + escape(", ".join(info["skipped"])))
        await send_message("\n".join(lines), silent=True)

        failed = []
        for i, path in enumerate(files, 1):
            await asyncio.sleep(PAUSE_BETWEEN_FILES_SECONDS)
            if not await send_document(path, caption=f"{i}/{len(files)}", silent=True):
                failed.append(path.name)

        await asyncio.sleep(PAUSE_BETWEEN_FILES_SECONDS)
        if failed:
            print(f"[backup] не ушли файлы: {', '.join(failed)}")
            await send_message("⚠️ <b>Бэкап неполный</b>, не ушли: " + escape(", ".join(failed)))
            return False
        await send_message(f"✅ <b>Бэкап {escape(info['stamp'])} отправлен целиком</b>\n\n{restore_help(len(info['db_parts']) > 1)}", silent=True)
        print(f"[backup] бэкап {info['stamp']} отправлен: {len(files)} файлов")
        return True


async def _dry_run(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    info = await build(out_dir)
    for path in info["db_parts"] + info["archives"]:
        print(f"{path}  {_mb(path.stat().st_size)}")
    print(f"картинок и файлов: {info['static_count']}, пропущено: {info['skipped'] or 'нет'}")


def main() -> None:
    if len(sys.argv) == 3 and sys.argv[1] == "--dry-run":
        asyncio.run(_dry_run(Path(sys.argv[2])))
    elif len(sys.argv) == 1:
        sys.exit(0 if asyncio.run(run_backup()) else 1)
    else:
        sys.exit("использование: python -m backend.scripts.backup [--dry-run <папка>]")


if __name__ == "__main__":
    main()
