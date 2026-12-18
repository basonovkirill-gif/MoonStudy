"""Импорт расписания из Excel-файлов колледжа в SQLite.

Использование:
    python import_schedule.py ./расписание
    python import_schedule.py ./расписание --db moonstudy.db

Ожидаемая структура: папка с .xlsx-файлами, имена которых начинаются с ДД.ММ.ГГГГ.
"""
from __future__ import annotations

import argparse
import asyncio
import re
from datetime import datetime
from pathlib import Path

import aiosqlite
import openpyxl

DB_SCHEMA = """
CREATE TABLE IF NOT EXISTS lessons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lesson_date TEXT NOT NULL,
    group_name TEXT NOT NULL,
    lesson_number INTEGER NOT NULL,
    start_time TEXT,
    end_time TEXT,
    subject TEXT,
    teacher TEXT,
    room TEXT,
    source_file TEXT,
    UNIQUE(lesson_date, group_name, lesson_number)
);
"""

GROUP_COLUMNS = (5, 10, 15, 20, 25, 30)
DATE_RE = re.compile(r"(\d{2}\.\d{2}\.\d{4})")
TIME_RE = re.compile(r"^\s*(\d{1,2}[.:]\d{2})\s*[-–—]\s*(\d{1,2}[.:]\d{2})\s*$")


def clean(value) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def parse_date(filename: str) -> str | None:
    match = DATE_RE.search(filename)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%d.%m.%Y").date().isoformat()
    except ValueError:
        return None


def parse_workbook(path: Path):
    lesson_date = parse_date(path.name)
    if not lesson_date:
        return []

    workbook = openpyxl.load_workbook(path, data_only=True, read_only=False)
    worksheet = workbook[workbook.sheetnames[0]]
    imported = []
    active_groups: dict[int, str] = {}

    for row in range(1, worksheet.max_row + 1):
        # В одном листе может быть несколько блоков с разными наборами групп.
        if clean(worksheet.cell(row, 3).value).lower() == "группа:":
            active_groups = {
                col: clean(worksheet.cell(row, col).value)
                for col in GROUP_COLUMNS
                if clean(worksheet.cell(row, col).value)
            }
            continue

        time_value = clean(worksheet.cell(row, 3).value)
        time_match = TIME_RE.match(time_value)
        if not time_match or not active_groups:
            continue

        pair_value = clean(worksheet.cell(row, 1).value)
        try:
            pair_number = int(pair_value)
        except (TypeError, ValueError):
            continue

        start_time = time_match.group(1).replace(".", ":")
        end_time = time_match.group(2).replace(".", ":")
        teacher_row = row + 1 if row + 1 <= worksheet.max_row else row

        for base_col, group_name in active_groups.items():
            parts = []
            teachers = []
            rooms = []

            # Внутри блока группы предусмотрены две подгруппы:
            # первая — базовый столбец, вторая — через два столбца.
            for subgroup, subject_col in ((1, base_col), (2, base_col + 2)):
                subject = clean(worksheet.cell(row, subject_col).value)
                teacher = clean(worksheet.cell(teacher_row, subject_col).value)

                # Аудитория располагается в колонке «Ауд.» блока.
                # Если у второй подгруппы отдельная аудитория, она может
                # находиться в следующей колонке.
                room_col = base_col + (3 if subgroup == 1 else 4)
                room = clean(worksheet.cell(row, room_col).value)

                if subject:
                    prefix = f"Подгр. {subgroup}: " if subgroup == 2 or clean(
                        worksheet.cell(row, base_col + 2).value
                    ) else ""
                    parts.append(prefix + subject)
                    if teacher:
                        teachers.append((f"Подгр. {subgroup}: " if prefix else "") + teacher)
                    if room:
                        rooms.append((f"Подгр. {subgroup}: " if prefix else "") + room)

            if not parts:
                continue

            imported.append({
                "lesson_date": lesson_date,
                "group_name": group_name,
                "lesson_number": pair_number,
                "start_time": start_time,
                "end_time": end_time,
                "subject": " / ".join(parts),
                "teacher": " / ".join(teachers),
                "room": " / ".join(rooms),
                "source_file": path.name,
            })

    workbook.close()
    return imported


async def import_directory(folder: Path, db_path: str):
    files = sorted(folder.rglob("*.xlsx"))
    if not files:
        raise SystemExit(f"В папке {folder} не найдены .xlsx-файлы.")

    parsed = []
    errors = []
    for path in files:
        try:
            parsed.extend(parse_workbook(path))
        except Exception as exc:
            errors.append(f"{path.name}: {exc}")

    async with aiosqlite.connect(db_path) as db:
        await db.execute(DB_SCHEMA)
        await db.executemany(
            """INSERT INTO lessons
               (lesson_date, group_name, lesson_number, start_time, end_time,
                subject, teacher, room, source_file)
               VALUES
               (:lesson_date, :group_name, :lesson_number, :start_time, :end_time,
                :subject, :teacher, :room, :source_file)
               ON CONFLICT(lesson_date, group_name, lesson_number) DO UPDATE SET
                 start_time=excluded.start_time,
                 end_time=excluded.end_time,
                 subject=excluded.subject,
                 teacher=excluded.teacher,
                 room=excluded.room,
                 source_file=excluded.source_file
            """,
            parsed,
        )
        await db.commit()

    groups = sorted({item["group_name"] for item in parsed})
    dates = sorted({item["lesson_date"] for item in parsed})
    print(f"Файлов найдено: {len(files)}")
    print(f"Занятий обработано: {len(parsed)}")
    print(f"Групп найдено: {len(groups)}")
    print(f"Даты: {dates[0] if dates else '—'} — {dates[-1] if dates else '—'}")
    print("Группы:", ", ".join(groups))
    if errors:
        print("\nФайлы с ошибками:")
        print("\n".join(errors))


def main():
    parser = argparse.ArgumentParser(description="Импорт расписания MoonStudy из Excel")
    parser.add_argument("folder", type=Path, help="Папка с Excel-файлами")
    parser.add_argument("--db", default="moonstudy.db", help="Путь к SQLite базе")
    args = parser.parse_args()
    if not args.folder.exists() or not args.folder.is_dir():
        raise SystemExit(f"Папка не найдена: {args.folder}")
    asyncio.run(import_directory(args.folder, args.db))


if __name__ == "__main__":
    main()
