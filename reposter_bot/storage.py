from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from uuid import uuid4

import aiosqlite
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter

logger = logging.getLogger(__name__)


class FileTooLarge(ValueError):
    pass


async def download_media(bot: Bot, file_id: str, directory: Path, name: str, kind: str) -> Path:
    try:
        file = await bot.get_file(file_id)
    except TelegramBadRequest as exc:
        if "file is too big" in exc.message.lower():
            raise FileTooLarge("Telegram download limit exceeded") from exc
        raise
    if not file.file_path:
        raise ValueError("Missing Telegram file path")
    suffix = Path(file.file_path).suffix
    if not suffix or len(suffix) > 12 or suffix == ".part":
        suffix = {"photo": ".jpg", "video": ".mp4", "animation": ".mp4", "audio": ".mp3"}.get(
            kind, ".bin"
        )
    await asyncio.to_thread(directory.mkdir, mode=0o700, parents=True, exist_ok=True)
    path = directory / f"{name}{suffix}"
    partial = directory / f"{name}.part"
    try:
        await bot.download_file(file.file_path, destination=partial, timeout=120)
        size = partial.stat().st_size
        if not size or (file.file_size is not None and size != file.file_size):
            raise ValueError("Incomplete Telegram download")
        partial.replace(path)
        return path
    finally:
        partial.unlink(missing_ok=True)


async def cache_media(
    connection: aiosqlite.Connection, bot: Bot, root: Path, media_id: int, file_id: str, kind: str
) -> None:
    path = await download_media(bot, file_id, root, f"{media_id}-{uuid4().hex}", kind)
    cursor = await connection.execute(
        "UPDATE queue_media SET local_path = ? WHERE id = ? AND file_id = ? "
        "AND local_path IS NULL AND item_id IN (SELECT id FROM queue_items "
        "WHERE status = 'queued' AND is_suggestion = 0)",
        (str(path), media_id, file_id),
    )
    if not cursor.rowcount:
        path.unlink(missing_ok=True)


async def cleanup_published(connection: aiosqlite.Connection) -> None:
    async with connection.execute(
        "SELECT m.id, m.local_path FROM queue_media m JOIN queue_items q ON q.id = m.item_id "
        "WHERE q.status = 'published' AND m.local_path IS NOT NULL"
    ) as cursor:
        rows = await cursor.fetchall()
    for media_id, local_path in rows:
        path = Path(local_path)
        try:
            await asyncio.to_thread(path.unlink, missing_ok=True)
        except OSError:
            logger.warning("Could not remove published media %s", media_id)
            continue
        await connection.execute(
            "UPDATE queue_media SET local_path = NULL WHERE id = ? AND local_path = ?",
            (media_id, local_path),
        )


def remove_orphans(root: Path, saved: set[Path]) -> None:
    if root.exists():
        for path in root.iterdir():
            if path.stem.split("-")[0].isdecimal() and path not in saved and path.is_file():
                path.unlink(missing_ok=True)


async def reconcile_files(connection: aiosqlite.Connection, root: Path) -> None:
    async with connection.execute(
        "SELECT id, local_path FROM queue_media WHERE local_path IS NOT NULL AND file_id != ''"
    ) as cursor:
        saved = {Path(path): media_id for media_id, path in await cursor.fetchall()}
    for path, media_id in saved.items():
        if not path.is_file():
            await connection.execute(
                "UPDATE queue_media SET local_path = NULL WHERE id = ? AND local_path = ?",
                (media_id, str(path)),
            )
    await asyncio.to_thread(remove_orphans, root, set(saved))


async def cache_queue(database_path: Path, bot: Bot) -> None:
    root = (await asyncio.to_thread(database_path.resolve)).parent / "queue-media"
    # A separate autocommit connection keeps downloads outside the publisher's transactions.
    async with aiosqlite.connect(database_path, isolation_level=None, timeout=10) as connection:
        await reconcile_files(connection, root)
        retry_at: dict[int, float] = {}
        loop = asyncio.get_running_loop()
        next_cleanup = 0.0
        while True:
            if loop.time() >= next_cleanup:
                await cleanup_published(connection)
                next_cleanup = loop.time() + 60
            async with connection.execute(
                "SELECT m.id, m.file_id, m.kind FROM queue_media m "
                "JOIN queue_items q ON q.id = m.item_id "
                "WHERE q.status = 'queued' AND q.is_suggestion = 0 AND m.local_path IS NULL "
                "AND m.telegram_only = 0 "
                "ORDER BY m.id DESC"
            ) as cursor:
                rows = await cursor.fetchall()
            batch = [row for row in rows if retry_at.get(row[0], 0) <= loop.time()][:6]
            if not batch:
                retry_at = {row[0]: retry_at[row[0]] for row in rows if row[0] in retry_at}
                await asyncio.sleep(2)
                continue
            results = await asyncio.gather(
                *(cache_media(connection, bot, root, *row) for row in batch),
                return_exceptions=True,
            )
            delay = 0
            for (media_id, _, _), result in zip(batch, results, strict=True):
                if isinstance(result, TelegramRetryAfter):
                    delay = max(delay, result.retry_after)
                elif isinstance(result, FileTooLarge):
                    await connection.execute(
                        "UPDATE queue_media SET telegram_only = 1 WHERE id = ?", (media_id,)
                    )
                elif isinstance(result, Exception):
                    # Never log URLs from download errors, as they contain the bot token.
                    logger.warning("Media %s: %s", media_id, type(result).__name__)
                    retry_at[media_id] = loop.time() + (
                        86400 if isinstance(result, TelegramBadRequest) else 300
                    )
            if delay:
                await asyncio.sleep(delay)


async def cache_worker(database_path: Path, bot: Bot) -> None:
    while True:
        try:
            await cache_queue(database_path, bot)
        except Exception as exc:
            logger.warning("Queue download worker interrupted: %s", type(exc).__name__)
            await asyncio.sleep(30)
