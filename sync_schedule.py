#!/usr/bin/env python3
"""Автоматически скачивает новые/изменённые Excel-файлы расписания и импортирует их в SQLite."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from pathlib import Path

import aiohttp

COLLEGE_PAGE = "https://energo37.ru/raspisanie-zanyatiy.php"
# Публичная папка расписаний, на которую ссылается страница колледжа.
DEFAULT_PUBLIC_URL = "https://disk.yandex.ru/d/S0ZjJcLJAoaAig"
API = "https://cloud-api.yandex.net/v1/disk/public/resources"
DOWNLOAD_API = API + "/download"
TIMEOUT = aiohttp.ClientTimeout(total=60)


async def discover_public_url(session: aiohttp.ClientSession, configured: str | None) -> str:
    if configured:
        return configured
    try:
        async with session.get(COLLEGE_PAGE, timeout=TIMEOUT) as response:
            response.raise_for_status()
            html = await response.text()
        links = re.findall(
            r'https?://(?:disk\.yandex\.(?:ru|com)|yadi\.sk)/[^\s"<>]+',
            html,
            flags=re.IGNORECASE,
        )
        if links:
            return links[0].replace("&amp;", "&")
    except Exception as exc:
        print(f"Предупреждение: страница колледжа недоступна ({exc}); использую сохранённую публичную папку.")
    return DEFAULT_PUBLIC_URL


async def get_json(session: aiohttp.ClientSession, url: str, params: dict) -> dict:
    async with session.get(url, params=params, timeout=TIMEOUT) as response:
        body = await response.text()
        if response.status >= 400:
            raise RuntimeError(f"HTTP {response.status} от Яндекс.Диска: {body[:400]}")
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise RuntimeError("Яндекс.Диск вернул неожиданный ответ.") from exc


async def list_folder(session: aiohttp.ClientSession, public_url: str, folder_path: str = "") -> list[dict]:
    params = {"public_key": public_url, "limit": 1000}
    if folder_path:
        params["path"] = folder_path
    data = await get_json(session, API, params)
    embedded = data.get("_embedded") or {}
    items = list(embedded.get("items") or [])
    total = int(embedded.get("total") or len(items))
    while len(items) < total:
        params["offset"] = len(items)
        data = await get_json(session, API, params)
        embedded = data.get("_embedded") or {}
        page = embedded.get("items") or []
        if not page:
            break
        items.extend(page)
    return items


async def find_workbooks(session: aiohttp.ClientSession, public_url: str) -> list[dict]:
    found: list[dict] = []

    async def walk(folder_path: str = ""):
        for item in await list_folder(session, public_url, folder_path):
            if item.get("type") == "dir":
                await walk(item.get("path", ""))
            elif item.get("type") == "file" and str(item.get("name", "")).lower().endswith(".xlsx"):
                found.append(item)

    await walk()
    return found


def read_manifest(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


async def download_one(
    session: aiohttp.ClientSession,
    public_url: str,
    item: dict,
    output_dir: Path,
    manifest: dict,
) -> bool:
    remote_path = item.get("path", "")
    relative_path = remote_path.split(":", 1)[-1].lstrip("/") or Path(item["name"]).name
    destination = output_dir / relative_path
    destination.parent.mkdir(parents=True, exist_ok=True)

    signature = {
        "modified": item.get("modified"),
        "size": item.get("size"),
        "resource_id": item.get("resource_id"),
    }
    if destination.is_file() and manifest.get(remote_path) == signature:
        return False

    info = await get_json(
        session,
        DOWNLOAD_API,
        {"public_key": public_url, "path": remote_path},
    )
    href = info.get("href")
    if not href:
        raise RuntimeError(f"Не удалось получить ссылку на файл {item.get('name')}")

    temporary = destination.with_name(destination.name + ".part")
    async with session.get(href, timeout=aiohttp.ClientTimeout(total=180)) as response:
        response.raise_for_status()
        with temporary.open("wb") as stream:
            async for chunk in response.content.iter_chunked(128 * 1024):
                stream.write(chunk)
    temporary.replace(destination)
    manifest[remote_path] = signature
    print(f"⬇️ {relative_path}")
    return True


async def run_sync(args) -> int:
    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = output_dir / ".moonstudy_downloads.json"
    manifest = read_manifest(manifest_path)

    headers = {"User-Agent": "MoonStudy timetable sync/1.0"}
    async with aiohttp.ClientSession(headers=headers) as session:
        public_url = await discover_public_url(session, args.public_url)
        print(f"Источник расписания: {public_url}")
        files = await find_workbooks(session, public_url)
        if not files:
            raise RuntimeError("В опубликованной папке не найдено файлов .xlsx.")

        changed = 0
        for item in sorted(files, key=lambda x: x.get("path", "")):
            if await download_one(session, public_url, item, output_dir, manifest):
                changed += 1

    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"Проверено файлов: {len(files)}; скачано новых/обновлённых: {changed}.")
    # Импортируем и при отсутствии новых файлов: это также восстанавливает базу,
    # если файлы уже скачаны, а SQLite была удалена или импорт прервался.
    if True:
        command = [
            sys.executable,
            str(Path(__file__).with_name("import_schedule.py")),
            str(output_dir),
            "--db",
            args.db,
        ]
        result = await asyncio.create_subprocess_exec(*command)
        code = await result.wait()
        if code:
            raise RuntimeError(f"Импорт Excel завершился с кодом {code}.")
    return changed


def main():
    parser = argparse.ArgumentParser(description="Синхронизация расписания MoonStudy")
    parser.add_argument("--public-url", default=os.getenv("SCHEDULE_PUBLIC_URL"))
    parser.add_argument("--output", default=os.getenv("SCHEDULE_DIR", "schedule_files"))
    parser.add_argument("--db", default=os.getenv("DB_PATH", "moonstudy.db"))
    args = parser.parse_args()
    try:
        asyncio.run(run_sync(args))
    except Exception as exc:
        print(f"Ошибка синхронизации: {exc}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
