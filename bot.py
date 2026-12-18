import asyncio
import logging
import os
import sys
from pathlib import Path
from datetime import date, timedelta

import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, ReplyKeyboardMarkup, KeyboardButton
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DB_PATH = os.getenv("DB_PATH", "moonstudy.db")
SYNC_INTERVAL = max(300, int(os.getenv("SCHEDULE_SYNC_INTERVAL", "1800")))


logging.basicConfig(level=logging.INFO)
dp = Dispatcher()

MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="📅 Сегодня"), KeyboardButton(text="➡️ Завтра")],
        [KeyboardButton(text="🗓 Неделя"), KeyboardButton(text="🔄 Сменить группу")],
        [KeyboardButton(text="🔔 Уведомления"), KeyboardButton(text="⚙️ Настройки")],
    ],
    resize_keyboard=True,
)

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                telegram_id INTEGER PRIMARY KEY,
                group_name TEXT NOT NULL,
                notifications INTEGER NOT NULL DEFAULT 1
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS lessons (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lesson_date TEXT NOT NULL,
                group_name TEXT NOT NULL,
                lesson_number INTEGER,
                start_time TEXT,
                end_time TEXT,
                subject TEXT,
                teacher TEXT,
                room TEXT,
                source_file TEXT,
                UNIQUE(lesson_date, group_name, lesson_number)
            )
        """)
        await db.commit()

async def get_user_group(telegram_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT group_name FROM users WHERE telegram_id = ?",
            (telegram_id,),
        )
        row = await cur.fetchone()
        return row[0] if row else None

async def save_user_group(telegram_id: int, group_name: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO users (telegram_id, group_name)
               VALUES (?, ?)
               ON CONFLICT(telegram_id) DO UPDATE SET group_name=excluded.group_name""",
            (telegram_id, group_name),
        )
        await db.commit()

async def show_lessons(message: Message, offset: int = 0):
    group_name = await get_user_group(message.from_user.id)
    if not group_name:
        await message.answer("Сначала выбери свою группу командой /start.")
        return

    target = date.today() + timedelta(days=offset)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """SELECT lesson_number, start_time, end_time, subject, teacher, room
               FROM lessons WHERE lesson_date=? AND group_name=?
               ORDER BY lesson_number""",
            (target.isoformat(), group_name),
        )
        rows = await cur.fetchall()

    if not rows:
        await message.answer(
            f"Для группы {group_name} пока нет расписания на {target.strftime('%d.%m.%Y')}. "
            "Возможно, колледж ещё не опубликовал файл."
        )
        return

    lines = [f"📚 <b>{group_name}</b> · {target.strftime('%d.%m.%Y')}"]
    for number, start, end, subject, teacher, room in rows:
        time = f"{start or '??:??'}–{end or '??:??'}"
        details = [x for x in (teacher, f"ауд. {room}" if room else None) if x]
        lines.append(f"\n<b>{number or '—'}.</b> {time}\n{subject or 'Предмет не указан'}")
        if details:
            lines.append(" · ".join(details))
    await message.answer("\n".join(lines), parse_mode="HTML")

@dp.message(CommandStart())
async def start(message: Message):
    group_name = await get_user_group(message.from_user.id)
    if group_name:
        await message.answer(
            f"С возвращением! Твоя группа: {group_name}.",
            reply_markup=MENU,
        )
    else:
        await message.answer(
            "Привет! Это MoonStudy 🌙\n\n"
            "Напиши точное название своей учебной группы, чтобы получать расписание."
        )

@dp.message(F.text == "📅 Сегодня")
async def today(message: Message):
    await show_lessons(message, 0)

@dp.message(F.text == "➡️ Завтра")
async def tomorrow(message: Message):
    await show_lessons(message, 1)

@dp.message(F.text == "🗓 Неделя")
async def week(message: Message):
    group_name = await get_user_group(message.from_user.id)
    if not group_name:
        await message.answer("Сначала выбери группу командой /start.")
        return
    for offset in range(7):
        await show_lessons(message, offset)

@dp.message(F.text == "🔄 Сменить группу")
async def change_group(message: Message):
    await message.answer("Напиши точное название новой группы.")

@dp.message(F.text == "🔔 Уведомления")
async def notifications(message: Message):
    await message.answer("Настройка уведомлений будет добавлена следующим этапом.")

@dp.message(F.text == "⚙️ Настройки")
async def settings(message: Message):
    await message.answer("Настройки MoonStudy будут расширены следующим этапом.")

@dp.message(F.text)
async def save_group_from_text(message: Message):
    group_name = message.text.strip()
    if len(group_name) > 40 or len(group_name) < 2:
        await message.answer("Не понял название группы. Напиши его ещё раз.")
        return
    await save_user_group(message.from_user.id, group_name)
    await message.answer(
        f"Группа сохранена: {group_name} ✅",
        reply_markup=MENU,
    )

async def schedule_sync_worker():
    """Проверяет официальную папку и импортирует новые Excel-файлы каждые N секунд."""
    script = Path(__file__).with_name("sync_schedule.py")
    while True:
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable, str(script), "--db", DB_PATH
            )
            code = await process.wait()
            if code == 0:
                logging.info("Проверка расписания завершена.")
            else:
                logging.error("Синхронизация расписания завершилась с кодом %s.", code)
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("Не удалось обновить расписание.")
        await asyncio.sleep(SYNC_INTERVAL)


async def main():
    if not TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN. Создай .env по образцу .env.example.")
    await init_db()
    bot = Bot(token=TOKEN)
    sync_task = asyncio.create_task(schedule_sync_worker())
    try:
        await dp.start_polling(bot)
    finally:
        sync_task.cancel()
        try:
            await sync_task
        except asyncio.CancelledError:
            pass

if __name__ == "__main__":
    asyncio.run(main())
